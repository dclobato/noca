#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Docker SDK bidirectional exec-socket adapter for the interactive bridge.

Every relayed protocol line crosses this adapter twice per round trip, so the
stream I/O runs on the event loop rather than the shared Docker SDK executor:
handing each read and write to a pool thread used to cost several hundred
microseconds per round trip and serialized concurrent interactive judgments.
Docker API calls (exec create/start/inspect, container kill) stay on the
executor because they are blocking HTTP requests, not stream I/O.
"""

from __future__ import annotations

import asyncio
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any

import docker

# One read takes whatever the daemon has buffered, up to this size, and may
# carry several frames; it matches the bridge pump's own read size.
_READ_CHUNK_BYTES = 65_536
_FRAME_HEADER_BYTES = 8
_STDERR_STREAM = 2


class _DockerFrameDecoder:
    """Incrementally split Docker's multiplexed stream into ``(stream, payload)`` frames.

    Each frame is an eight-byte header (stream type, three padding bytes, and a
    big-endian payload size) followed by the payload. Reads may split a header
    or payload, or carry several frames, so bytes are buffered until a frame is
    complete. Zero-length frames are dropped because the endpoint queues use
    ``b""`` as their EOF sentinel. Bytes still buffered at EOF are an incomplete
    frame and are never emitted.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()

    @property
    def buffered_bytes(self) -> int:
        """Return how many bytes of an incomplete frame are still buffered."""
        return len(self._buffer)

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        """Append ``data`` and return every frame it completes, in stream order."""
        buffer = self._buffer
        buffer += data
        frames: list[tuple[int, bytes]] = []
        cursor = 0
        while len(buffer) - cursor >= _FRAME_HEADER_BYTES:
            size = int.from_bytes(buffer[cursor + 4 : cursor + _FRAME_HEADER_BYTES], "big")
            end = cursor + _FRAME_HEADER_BYTES + size
            if len(buffer) < end:
                break
            if size:
                frames.append((buffer[cursor], bytes(buffer[cursor + _FRAME_HEADER_BYTES : end])))
            cursor = end
        # Compact once per read rather than once per frame.
        if cursor:
            del buffer[:cursor]
        return frames


class DockerExecEndpoint:
    """Expose one attached Docker exec as an `InteractiveEndpoint`.

    A plain ``socket.socket`` (``unix://`` and plain ``tcp://`` daemons) is
    switched to non-blocking mode and driven by the event loop. docker-py hands
    back other socket-like objects for TLS (``ssl.SSLSocket``) and SSH daemons,
    which asyncio's socket API cannot drive; those keep blocking I/O on the
    executor, one call per read or write, through the same frame decoder. That
    fallback is a deliberate, approved exception for non-default transports.
    """

    def __init__(
        self,
        *,
        docker_client: docker.DockerClient,
        container_id: str,
        exec_id: str,
        socket_owner: Any,
        raw_socket: socket.socket,
        executor: ThreadPoolExecutor,
    ) -> None:
        self._client = docker_client
        self._container_id = container_id
        self._exec_id = exec_id
        # Docker returns a socket-like owner (SocketIO for a Unix daemon) that
        # closes its inner `_sock` when finalized. Keep it alive for the whole
        # attached exec instead of retaining only the inner descriptor.
        self._socket_owner = socket_owner
        self._socket = raw_socket
        self._executor = executor
        self._native = type(raw_socket) is socket.socket
        if self._native:
            raw_socket.setblocking(False)
        self._pending_write: asyncio.Task[None] | None = None
        self._stdout: asyncio.Queue[bytes] = asyncio.Queue()
        self._stderr: asyncio.Queue[bytes] = asyncio.Queue()
        self._stdout_remainder = b""
        self._stderr_remainder = b""
        self._reader_task = asyncio.create_task(self._read_frames())

    @classmethod
    async def start(
        cls,
        *,
        docker_client: docker.DockerClient,
        container_id: str,
        command: list[str],
        executor: ThreadPoolExecutor,
        user: str = "root",
    ) -> DockerExecEndpoint:
        """Create and attach a non-TTY exec with stdin and multiplexed output.

        The exec runs isolate, whose sandboxed child starts with an empty
        environment, so variables the sandboxed process must read belong on the
        isolate command line (``--env``), not on the exec.
        """
        loop = asyncio.get_running_loop()
        created = await loop.run_in_executor(
            executor,
            lambda: docker_client.api.exec_create(
                container=container_id,
                cmd=command,
                stdin=True,
                stdout=True,
                stderr=True,
                tty=False,
                user=user,
            ),
        )
        exec_id = str(created["Id"])
        attached = await loop.run_in_executor(
            executor,
            lambda: docker_client.api.exec_start(exec_id, detach=False, tty=False, socket=True),
        )
        raw_socket = getattr(attached, "_sock", attached)
        return cls(
            docker_client=docker_client,
            container_id=container_id,
            exec_id=exec_id,
            socket_owner=attached,
            raw_socket=raw_socket,
            executor=executor,
        )

    async def _read_frames(self) -> None:
        """Demultiplex Docker's eight-byte stream headers into async queues."""
        decoder = _DockerFrameDecoder()
        try:
            while data := await self._recv_chunk():
                for stream, payload in decoder.feed(data):
                    (self._stderr if stream == _STDERR_STREAM else self._stdout).put_nowait(payload)
                # `sock_recv` returns without suspending while data is already
                # readable, so a peer that never stops writing would otherwise
                # starve the pumps, the output-limit counter and the watchdog.
                await asyncio.sleep(0)
            if decoder.buffered_bytes:
                # End of stream inside a frame: bytes were lost in transport. The
                # streams still end, but `reader_error` reports the break.
                raise ConnectionError(
                    f"attached exec stream ended inside a frame ({decoder.buffered_bytes} bytes buffered)"
                )
        finally:
            self._close_transport()
            self._stdout.put_nowait(b"")
            self._stderr.put_nowait(b"")

    async def _recv_chunk(self) -> bytes:
        """Return the next bytes from the attached stream, or ``b""`` at EOF."""
        loop = asyncio.get_running_loop()
        if self._native:
            return await loop.sock_recv(self._socket, _READ_CHUNK_BYTES)
        return await loop.run_in_executor(self._executor, self._socket.recv, _READ_CHUNK_BYTES)

    def _close_transport(self) -> None:
        """Close the attached exec's HTTP response and socket in a fixed order.

        Docker pins the HTTP response to the socket owner, forming a reference
        cycle. Left to the garbage collector, the cycle is finalized in an
        arbitrary order and Python 3.14's response cleanup can flush an
        already-closed file. Closing the response first tears the chain down
        top-down: response, buffered reader, SocketIO, then the descriptor.

        On the event-loop path the descriptor's selector registrations are
        dropped before it closes, so none outlives it, and a write still waiting
        on backpressure is cancelled; `write_stdin` reports it as a broken pipe.
        Calling this again is harmless.
        """
        if self._native and (fd := self._socket.fileno()) != -1:
            loop = asyncio.get_running_loop()
            loop.remove_reader(fd)
            loop.remove_writer(fd)
        if self._pending_write is not None:
            self._pending_write.cancel()
        response = getattr(self._socket_owner, "_response", None)
        if response is not None:
            with suppress(Exception):
                response.close()
        with suppress(OSError):
            self._socket.close()

    @property
    def reader_error(self) -> BaseException | None:
        """Return the transport error that ended the output streams, if one did.

        The frame reader turns any error into end-of-stream and ``wait()``
        suppresses it, so a caller that must tell a finished program from a
        broken stream (the output checker, #381) reads it here after ``wait()``.
        ``None`` while the reader runs, after a clean end, or after cancellation.
        """
        task = self._reader_task
        if not task.done() or task.cancelled():
            return None
        return task.exception()

    async def read_stdout(self, size: int) -> bytes:
        """Read the next stdout frame, bounded to the requested size."""
        chunk, self._stdout_remainder = await self._read_bounded(
            self._stdout,
            self._stdout_remainder,
            size,
        )
        return chunk

    async def read_stderr(self, size: int) -> bytes:
        """Read the next stderr frame, bounded to the requested size."""
        chunk, self._stderr_remainder = await self._read_bounded(
            self._stderr,
            self._stderr_remainder,
            size,
        )
        return chunk

    @staticmethod
    async def _read_bounded(
        queue: asyncio.Queue[bytes],
        remainder: bytes,
        size: int,
    ) -> tuple[bytes, bytes]:
        """Return at most ``size`` bytes without discarding a frame suffix."""
        if size <= 0:
            return b"", remainder
        payload = remainder or await queue.get()
        return payload[:size], payload[size:]

    async def write_stdin(self, data: bytes) -> None:
        """Write protocol bytes to the attached exec stdin.

        Raises:
            OSError: The stream is closed or broken. A write cut short by the
                transport closing raises `BrokenPipeError`, as a blocking
                ``sendall`` on a closed socket would.
        """
        loop = asyncio.get_running_loop()
        if not self._native:
            await loop.run_in_executor(self._executor, self._socket.sendall, data)
            return
        write = asyncio.create_task(loop.sock_sendall(self._socket, data))
        self._pending_write = write
        try:
            await write
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            raise BrokenPipeError("attached exec stream closed during write") from None
        finally:
            self._pending_write = None

    async def close_stdin(self) -> None:
        """Half-close the attached socket's write direction."""
        with suppress(OSError):
            self._socket.shutdown(socket.SHUT_WR)

    async def wait(self) -> tuple[int | None, int | None]:
        """Wait for exec completion and return its clean exit code when available."""
        with suppress(Exception):
            await self._reader_task
        try:
            info: dict[str, Any] = await asyncio.get_running_loop().run_in_executor(
                self._executor,
                self._client.api.exec_inspect,
                self._exec_id,
            )
        except Exception:
            return None, None
        exit_code = info.get("ExitCode")
        return (int(exit_code) if exit_code is not None else None, None)

    async def terminate(self) -> None:
        """Kill the disposable container that owns the attached exec."""
        container = await asyncio.get_running_loop().run_in_executor(
            self._executor,
            self._client.containers.get,
            self._container_id,
        )
        with suppress(Exception):
            await asyncio.get_running_loop().run_in_executor(
                self._executor,
                lambda: container.kill(signal="SIGKILL"),
            )
