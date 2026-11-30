#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A test-case file held open past its authorization, and its one response.

:mod:`shared.services.locked_testcase_reads` decides under the problem lock that a
file may be served and opens it there; the handle then outlives the lock and the
request's transaction. This module owns that handle from the moment the worker
thread opens it until the response has finished with it, whatever cancels,
disconnects or fails in between.
"""

from __future__ import annotations

import os
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

import anyio
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

#: Bytes read from the pinned handle per streamed chunk.
_CHUNK_BYTES = 64 * 1024


@dataclass(slots=True)
class PinnedFile:
    """A test-case file opened under the problem lock.

    Attributes:
        handle: The open binary handle. Its owner must close it, which
            :func:`pinned_file_response` does whatever happens to the stream.
        size: The file's size when it was opened.
        filename: The download's suggested file name.
    """

    handle: BinaryIO
    size: int
    filename: str

    def close(self) -> None:
        """Close the handle; safe to call more than once."""
        self.handle.close()


def _content_disposition(filename: str) -> str:
    """Build an RFC 5987 ``Content-Disposition`` header safe for non-Latin-1 names."""
    try:
        filename.encode("latin-1")
    except UnicodeEncodeError:
        quoted = quote(filename, safe="")
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'


class PinnedFileResponse(StreamingResponse):
    """A streamed attachment that always closes its pinned handle.

    The handle is closed when the body finishes, when reading fails, and when
    the client disconnects or the request is cancelled -- including before the
    first chunk, when a generator's own ``finally`` would never run.
    """

    def __init__(self, pinned: PinnedFile, *, media_type: str = "text/plain; charset=utf-8") -> None:
        """Build the response over ``pinned``.

        Args:
            pinned: The file to stream; owned by the response from now on.
            media_type: HTTP ``Content-Type`` for the attachment.
        """
        self._pinned = pinned
        super().__init__(
            _iter_chunks(pinned),
            media_type=media_type,
            headers={
                "Content-Disposition": _content_disposition(pinned.filename),
                "Content-Length": str(pinned.size),
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Stream the file, closing the handle however the stream ends.

        The close runs in a worker thread, shielded from cancellation: a
        cancelled request can leave a chunk read still running in its worker,
        and closing a buffered file waits for that read, which must not stall the
        event loop.
        """
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self._pinned.close)


async def _iter_chunks(pinned: PinnedFile) -> AsyncIterator[bytes]:
    """Yield at most ``pinned.size`` bytes from the handle, off the event loop.

    Bounded by the size observed at open time, so the body never exceeds the
    ``Content-Length`` already sent. Edits never rewrite a published file in
    place -- promotion swaps whole directories by rename, so the pinned inode
    keeps its bytes -- but should the file still come up short, the stream
    fails rather than end early, so the client sees an aborted transfer instead
    of a truncated file that looks complete.

    Raises:
        OSError: If the file ends before ``pinned.size`` bytes.
    """
    remaining = pinned.size
    while remaining > 0:
        chunk = await anyio.to_thread.run_sync(pinned.handle.read, min(_CHUNK_BYTES, remaining))
        if not chunk:
            raise OSError(f"{pinned.filename} ended {remaining} bytes before its advertised size")
        remaining -= len(chunk)
        yield chunk


def pinned_file_response(
    pinned: PinnedFile,
    *,
    media_type: str = "text/plain; charset=utf-8",
) -> PinnedFileResponse:
    """Return the one response contract for a pinned download.

    Args:
        pinned: The file opened by :func:`open_pinned_file`.
        media_type: HTTP ``Content-Type`` for the attachment.

    Returns:
        PinnedFileResponse: A streamed attachment that closes ``pinned`` on exit.
    """
    try:
        if media_type == "text/plain; charset=utf-8":
            return PinnedFileResponse(pinned)
        return PinnedFileResponse(pinned, media_type=media_type)
    except BaseException:
        pinned.close()
        raise


def _open_handle(path: Path) -> BinaryIO:
    """Open ``path`` for binary reading."""
    return path.open("rb")


class _OpenSlot:
    """Owns a handle opened in a worker thread until the request takes it.

    Cancelling the awaiting task does not stop the worker: ``to_thread`` keeps
    running ``open()`` and drops its result. Whichever side comes second closes
    the handle -- the worker if the request already gave up, the request if the
    worker already delivered -- so no path leaks it.
    """

    def __init__(self) -> None:
        """Start empty and claimed by nobody."""
        self._lock = threading.Lock()
        self._opened: PinnedFile | None = None
        self._abandoned = False

    def open(self, path: Path, filename: str) -> PinnedFile | None:
        """Open ``path`` in the worker; close it at once if already abandoned.

        Returns:
            PinnedFile | None: The open file, or ``None`` when nobody waits for it.

        Raises:
            FileNotFoundError: If the file does not exist.
        """
        handle = _open_handle(path)
        try:
            pinned = PinnedFile(handle=handle, size=os.fstat(handle.fileno()).st_size, filename=filename)
        except BaseException:
            handle.close()
            raise
        with self._lock:
            if not self._abandoned:
                self._opened = pinned
                return pinned
        pinned.close()
        return None

    def abandon(self) -> None:
        """Give up on the result, closing a handle the worker already opened."""
        with self._lock:
            self._abandoned = True
            opened, self._opened = self._opened, None
        if opened is not None:
            opened.close()

    def take(self) -> None:
        """Hand the delivered handle to the caller; ``abandon`` no longer closes it."""
        with self._lock:
            self._opened = None


async def open_pinned_file(path: Path, filename: str) -> PinnedFile:
    """Open ``path`` off the event loop, never leaking the handle on cancellation.

    Args:
        path: The file to open.
        filename: The download's suggested file name.

    Returns:
        PinnedFile: The open file, now owned by the caller.

    Raises:
        FileNotFoundError: If the file does not exist.
    """
    slot = _OpenSlot()
    try:
        pinned = await anyio.to_thread.run_sync(slot.open, path, filename)
    except BaseException:
        slot.abandon()
        raise
    slot.take()
    if pinned is None:  # pragma: no cover - only an abandoned slot returns None
        raise RuntimeError(f"{filename} was opened for nobody")
    return pinned
