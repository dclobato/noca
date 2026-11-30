#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Docker exec-socket endpoint: frame decoding, event-loop I/O and cleanup.

The endpoint tests drive a real ``socket.socketpair()``: the endpoint owns one
end, as it owns the attached exec socket, and the test plays the Docker daemon
on the other.
"""

from __future__ import annotations

import asyncio
import os
import socket
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock

import pytest

from autojudge.docker_interactive_endpoint import DockerExecEndpoint, _DockerFrameDecoder

STDOUT = 1
STDERR = 2


def _frame(stream: int, payload: bytes) -> bytes:
    """Encode one Docker multiplexed-stream frame."""
    return bytes([stream, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload


class _RecordingExecutor(ThreadPoolExecutor):
    """Thread pool that records every callable submitted to it."""

    def __init__(self) -> None:
        super().__init__(max_workers=2)
        self.submitted: list[Callable[..., Any]] = []

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        self.submitted.append(fn)
        return super().submit(fn, *args, **kwargs)


@pytest.fixture
def executor() -> Iterator[_RecordingExecutor]:
    pool = _RecordingExecutor()
    try:
        yield pool
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _endpoint(raw_socket: socket.socket, executor: ThreadPoolExecutor, owner: Any = None) -> DockerExecEndpoint:
    """Attach an endpoint to ``raw_socket`` as `DockerExecEndpoint.start` would."""
    return DockerExecEndpoint(
        docker_client=MagicMock(),
        container_id="container-id",
        exec_id="exec-id",
        socket_owner=owner if owner is not None else MagicMock(_sock=raw_socket),
        raw_socket=raw_socket,
        executor=executor,
    )


async def _drain(read: Callable[[int], Any]) -> bytes:
    """Read a stream until its EOF sentinel."""
    received = bytearray()
    while chunk := await read(65_536):
        received += chunk
    return bytes(received)


# --- frame decoder -----------------------------------------------------------


def test_decoder_reassembles_a_header_split_across_reads() -> None:
    decoder = _DockerFrameDecoder()
    frame = _frame(STDOUT, b"hello\n")

    assert decoder.feed(frame[:3]) == []
    assert decoder.feed(frame[3:]) == [(STDOUT, b"hello\n")]
    assert decoder.buffered_bytes == 0


def test_decoder_reassembles_a_payload_split_across_reads() -> None:
    decoder = _DockerFrameDecoder()
    frame = _frame(STDOUT, b"0123456789")

    assert decoder.feed(frame[:12]) == []
    assert decoder.feed(frame[12:15]) == []
    assert decoder.feed(frame[15:]) == [(STDOUT, b"0123456789")]


def test_decoder_returns_every_frame_coalesced_in_one_read_in_order() -> None:
    decoder = _DockerFrameDecoder()
    data = _frame(STDOUT, b"a") + _frame(STDERR, b"warn") + _frame(STDOUT, b"b") + _frame(STDOUT, b"c")[:5]

    assert decoder.feed(data) == [(STDOUT, b"a"), (STDERR, b"warn"), (STDOUT, b"b")]
    assert decoder.buffered_bytes == 5


def test_decoder_drops_zero_length_frames() -> None:
    """``b""`` is the queue EOF sentinel, so an empty frame must never be emitted."""
    decoder = _DockerFrameDecoder()

    assert decoder.feed(_frame(STDOUT, b"") + _frame(STDOUT, b"x") + _frame(STDERR, b"")) == [(STDOUT, b"x")]
    assert decoder.buffered_bytes == 0


@pytest.mark.parametrize("cut", [1, 7, 8, 11], ids=["header-1", "header-7", "header-only", "partial-payload"])
def test_decoder_never_emits_a_truncated_frame(cut: int) -> None:
    decoder = _DockerFrameDecoder()

    assert decoder.feed(_frame(STDOUT, b"payload")[:cut]) == []
    assert decoder.buffered_bytes == cut


# --- endpoint over a socket pair ----------------------------------------------


async def test_fragmented_frames_reach_their_own_streams_in_order(executor: _RecordingExecutor) -> None:
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)
    stdout_payloads = [f"line {i}\n".encode() for i in range(200)]
    stream = b"".join(_frame(STDOUT, p) + _frame(STDERR, b"e%d;" % i) for i, p in enumerate(stdout_payloads))

    def daemon_writes() -> None:
        for offset in range(0, len(stream), 7):
            daemon.sendall(stream[offset : offset + 7])
        daemon.close()

    writer = threading.Thread(target=daemon_writes)
    writer.start()
    stdout, stderr = await asyncio.gather(_drain(endpoint.read_stdout), _drain(endpoint.read_stderr))
    writer.join()

    assert stdout == b"".join(stdout_payloads)
    assert stderr == b"".join(b"e%d;" % i for i in range(200))
    await endpoint.wait()


async def test_frame_suffix_is_retained_across_bounded_reads() -> None:
    """A protocol frame larger than one pump read must not lose bytes."""
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    await queue.put(b"abcdefgh")

    first, remainder = await DockerExecEndpoint._read_bounded(queue, b"", 3)
    second, remainder = await DockerExecEndpoint._read_bounded(queue, remainder, 3)
    third, remainder = await DockerExecEndpoint._read_bounded(queue, remainder, 3)

    assert first + second + third == b"abcdefgh"
    assert remainder == b""


async def test_output_after_stdin_half_close_is_still_delivered(executor: _RecordingExecutor) -> None:
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)

    await endpoint.write_stdin(b"question\n")
    await endpoint.close_stdin()
    assert await asyncio.to_thread(daemon.recv, 64) == b"question\n"
    assert await asyncio.to_thread(daemon.recv, 64) == b""

    daemon.sendall(_frame(STDOUT, b"answer\n"))
    daemon.close()

    assert await _drain(endpoint.read_stdout) == b"answer\n"
    await endpoint.wait()


async def test_a_write_under_backpressure_waits_without_blocking_the_loop(executor: _RecordingExecutor) -> None:
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)
    payload = os.urandom(8 * 1024 * 1024)  # far beyond both socket buffers
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.001)

    ticking = asyncio.create_task(ticker())
    write = asyncio.create_task(endpoint.write_stdin(payload))
    await asyncio.sleep(0.05)
    assert not write.done()
    progress_while_blocked = ticks

    def daemon_reads() -> bytes:
        received = bytearray()
        while len(received) < len(payload):
            received += daemon.recv(1 << 20)
        return bytes(received)

    received = await asyncio.to_thread(daemon_reads)
    await write
    ticking.cancel()
    daemon.close()
    await endpoint.wait()

    assert progress_while_blocked > 5
    assert received == payload


async def test_a_continuously_readable_stream_does_not_starve_the_loop(
    executor: _RecordingExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader must yield even when every receive returns data at once.

    ``loop.sock_recv`` completes without suspending whenever the socket already
    holds data. A real peer cannot reliably keep a socket pair that full, so the
    receive is replaced by one that always has a frame ready.
    """
    loop = asyncio.get_running_loop()
    receives = 0
    ticks = 0
    ticks_seen_by_reader: list[int] = []

    async def always_ready(sock: socket.socket, size: int) -> bytes:
        del sock, size
        nonlocal receives
        receives += 1
        if receives % 500 == 0:
            ticks_seen_by_reader.append(ticks)
        return _frame(STDOUT, b"x") if receives <= 2_000 else b""

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)

    ticking = asyncio.create_task(ticker())
    monkeypatch.setattr(loop, "sock_recv", always_ready)
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)
    await endpoint.wait()
    ticking.cancel()
    daemon.close()

    # Another task kept running between the reader's receives, not only after EOF.
    assert ticks_seen_by_reader[0] > 0
    assert ticks_seen_by_reader == sorted(set(ticks_seen_by_reader))


async def test_daemon_disconnect_wakes_both_consumers(executor: _RecordingExecutor) -> None:
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)
    daemon.sendall(_frame(STDOUT, b"partial")[:10])
    daemon.close()

    assert await endpoint.read_stdout(65_536) == b""
    assert await endpoint.read_stderr(65_536) == b""
    await endpoint.wait()


async def test_cancelling_the_reader_wakes_both_consumers_and_closes_the_socket(
    executor: _RecordingExecutor,
) -> None:
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)
    await asyncio.sleep(0)

    endpoint._reader_task.cancel()

    assert await endpoint.read_stdout(65_536) == b""
    assert await endpoint.read_stderr(65_536) == b""
    assert ours.fileno() == -1
    daemon.close()


async def test_a_write_pending_when_the_stream_closes_raises_broken_pipe(executor: _RecordingExecutor) -> None:
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)
    fd = ours.fileno()
    write = asyncio.create_task(endpoint.write_stdin(os.urandom(8 * 1024 * 1024)))
    await asyncio.sleep(0.05)
    assert not write.done()

    daemon.shutdown(socket.SHUT_WR)  # the exec's output ends while its stdin is still full

    with pytest.raises(BrokenPipeError):
        await write
    await endpoint.wait()
    loop = asyncio.get_running_loop()
    assert ours.fileno() == -1
    assert not loop.remove_reader(fd)
    assert not loop.remove_writer(fd)
    daemon.close()


async def test_repeated_attach_and_cleanup_leaks_no_tasks_or_descriptors(executor: _RecordingExecutor) -> None:
    baseline_fds = len(os.listdir("/proc/self/fd"))
    baseline_tasks = asyncio.all_tasks()

    for _ in range(50):
        ours, daemon = socket.socketpair()
        endpoint = _endpoint(ours, executor)
        await endpoint.write_stdin(b"ping\n")
        daemon.sendall(_frame(STDOUT, b"pong\n"))
        assert await endpoint.read_stdout(65_536) == b"pong\n"
        daemon.close()
        await endpoint.wait()

    assert asyncio.all_tasks() == baseline_tasks
    assert len(os.listdir("/proc/self/fd")) == baseline_fds


async def test_stream_io_submits_no_executor_work(executor: _RecordingExecutor) -> None:
    """Only the Docker API calls (create, start, inspect) may use the executor."""
    ours, daemon = socket.socketpair()
    docker_client = MagicMock()
    docker_client.api.exec_create.return_value = {"Id": "exec-id"}
    docker_client.api.exec_start.return_value = MagicMock(_sock=ours)
    docker_client.api.exec_inspect.return_value = {"ExitCode": 0}

    endpoint = await DockerExecEndpoint.start(
        docker_client=docker_client, container_id="container-id", command=["true"], executor=executor
    )
    assert len(executor.submitted) == 2

    for index in range(20):
        await endpoint.write_stdin(b"%d\n" % index)
        assert await asyncio.to_thread(daemon.recv, 64) == b"%d\n" % index
        daemon.sendall(_frame(STDOUT, b"ok\n") + _frame(STDERR, b"log\n"))
        assert await endpoint.read_stdout(65_536) == b"ok\n"
        assert await endpoint.read_stderr(65_536) == b"log\n"
    await endpoint.close_stdin()
    daemon.close()
    assert len(executor.submitted) == 2

    assert await endpoint.wait() == (0, None)
    assert executor.submitted[2:] == [docker_client.api.exec_inspect]


async def test_a_non_plain_socket_falls_back_to_the_executor(executor: _RecordingExecutor) -> None:
    """TLS and SSH daemons hand back socket-like objects asyncio cannot drive."""

    class _WrappedSocket(socket.socket):
        """Stand-in for a socket subclass such as ``ssl.SSLSocket``."""

    ours, daemon = socket.socketpair()
    wrapped = _WrappedSocket(fileno=ours.detach())
    endpoint = _endpoint(wrapped, executor)

    await endpoint.write_stdin(b"hello\n")
    assert await asyncio.to_thread(daemon.recv, 64) == b"hello\n"
    daemon.sendall(_frame(STDOUT, b"world\n"))
    daemon.close()

    assert await _drain(endpoint.read_stdout) == b"world\n"
    await endpoint.wait()
    assert wrapped.gettimeout() is None  # left in blocking mode
    assert wrapped.sendall in executor.submitted
    assert wrapped.recv in executor.submitted


# --- ownership and cleanup order ----------------------------------------------


async def test_the_owner_is_retained_and_only_the_raw_socket_is_closed(executor: _RecordingExecutor) -> None:
    """Unwrapping SocketIO must not let its owner close the live exec socket."""
    ours, daemon = socket.socketpair()
    owner = MagicMock(_sock=ours)
    endpoint = _endpoint(ours, executor, owner)
    daemon.close()
    await endpoint.wait()

    assert endpoint._socket_owner is owner
    assert ours.fileno() == -1
    owner.close.assert_not_called()


async def test_the_http_response_closes_before_the_descriptor_and_cleanup_repeats_safely(
    executor: _RecordingExecutor,
) -> None:
    ours, daemon = socket.socketpair()
    events: list[str] = []

    class _Response:
        def close(self) -> None:
            events.append("response-closed-with-socket-open" if ours.fileno() != -1 else "response-closed-late")

    owner = MagicMock(_sock=ours, _response=_Response())
    endpoint = _endpoint(ours, executor, owner)
    daemon.close()
    await endpoint.wait()
    endpoint._close_transport()

    assert events == ["response-closed-with-socket-open", "response-closed-late"]
    assert ours.fileno() == -1


@pytest.mark.parametrize("cut", [3, 10], ids=["inside-the-header", "inside-the-payload"])
async def test_a_stream_ending_inside_a_frame_is_reported(executor: _RecordingExecutor, cut: int) -> None:
    """A truncated frame is a broken transport the output checker must not take for a clean end (#381)."""
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)
    daemon.sendall(_frame(STDOUT, b"kept\n") + _frame(STDOUT, b"lost payload")[:cut])
    daemon.close()

    stdout = await _drain(endpoint.read_stdout)
    await endpoint.wait()

    assert stdout == b"kept\n"
    assert isinstance(endpoint.reader_error, ConnectionError)


async def test_a_clean_end_reports_no_reader_error(executor: _RecordingExecutor) -> None:
    ours, daemon = socket.socketpair()
    endpoint = _endpoint(ours, executor)
    daemon.sendall(_frame(STDOUT, b"done\n"))
    daemon.close()

    assert await _drain(endpoint.read_stdout) == b"done\n"
    await endpoint.wait()
    assert endpoint.reader_error is None
