#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Ownership of a download's pinned handle, from the worker's ``open()`` to the response (#13).

Cancelling the request does not stop a ``to_thread`` worker, so a handle the
worker opens after the request gave up must still be closed; and a file that
comes up short of its advertised size must fail the stream, not end it.
"""

from __future__ import annotations

import asyncio
import io
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, cast

import pytest
from starlette.requests import ClientDisconnect

import shared.services.pinned_file as pinned_module
from shared.services.pinned_file import PinnedFile, open_pinned_file, pinned_file_response


@pytest.fixture
def sample(tmp_path: Path) -> Path:
    path = tmp_path / "001.out"
    path.write_bytes(b"reference\n")
    return path


async def _wait_for(predicate: Any) -> None:
    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_poll(), timeout=5)


async def test_cancelling_while_the_worker_opens_closes_the_late_handle(
    sample: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, resume = threading.Event(), threading.Event()
    handles: list[BinaryIO] = []
    original = pinned_module._open_handle

    def _slow_open(path: Path) -> BinaryIO:
        handle = original(path)
        handles.append(handle)
        started.set()
        resume.wait(5)
        return handle

    monkeypatch.setattr(pinned_module, "_open_handle", _slow_open)
    request = asyncio.create_task(open_pinned_file(sample, "001.out"))
    await _wait_for(started.is_set)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert not handles[0].closed  # the worker is still inside open()
    resume.set()
    await _wait_for(lambda: handles[0].closed)


def test_abandoning_after_delivery_closes_and_taking_keeps_the_handle(sample: Path) -> None:
    delivered = pinned_module._OpenSlot()
    pinned = delivered.open(sample, "001.out")
    assert pinned is not None
    delivered.abandon()
    assert pinned.handle.closed

    taken = pinned_module._OpenSlot()
    kept = taken.open(sample, "001.out")
    assert kept is not None
    taken.take()
    taken.abandon()
    assert not kept.handle.closed
    kept.close()


async def test_a_missing_file_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        await open_pinned_file(tmp_path / "absent.out", "absent.out")


async def test_a_file_shorter_than_its_size_fails_the_stream_and_closes(sample: Path) -> None:
    pinned = await open_pinned_file(sample, "001.out")
    pinned = PinnedFile(handle=pinned.handle, size=pinned.size + 5, filename=pinned.filename)
    body = bytearray()

    async def receive() -> dict[str, Any]:
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    response = pinned_file_response(pinned)
    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
    # Under ASGI 2.4, Starlette reports a failed body read as a client disconnect.
    with pytest.raises((OSError, ClientDisconnect)):
        await response(scope, receive, send)
    assert bytes(body) == b"reference\n"
    assert pinned.handle.closed


class _GatedRaw(io.RawIOBase):
    """A raw stream whose read blocks until released, as a slow disk would."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        self.started.set()
        self.release.wait(5)
        buffer[:1] = b"x"
        return 1


async def test_cancelling_during_a_read_closes_without_stalling_the_loop() -> None:
    """C13: closing a buffered file waits for its in-flight read; that wait stays off the loop."""
    raw = _GatedRaw()
    handle = io.BufferedReader(raw)
    response = pinned_file_response(PinnedFile(handle=cast(BinaryIO, handle), size=10, filename="g.txt"))

    async def receive() -> dict[str, Any]:
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(_message: dict[str, Any]) -> None:
        return None

    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
    streaming = asyncio.create_task(response(scope, receive, send))
    await _wait_for(raw.started.is_set)
    threading.Timer(0.4, raw.release.set).start()
    streaming.cancel()
    started = time.monotonic()
    await asyncio.sleep(0.01)
    assert time.monotonic() - started < 0.2  # the loop kept running while the read finished
    with pytest.raises(asyncio.CancelledError):
        await streaming
    assert handle.closed


async def test_pinned_file_response_supports_zip_media_type_without_conditional_headers(sample: Path) -> None:
    """Archive downloads stream via PinnedFileResponse with application/zip and no Range/Last-Modified."""
    pinned = await open_pinned_file(sample, "bundle.zip")
    response = pinned_file_response(pinned, media_type="application/zip")
    assert response.media_type == "application/zip"
    assert response.headers["content-disposition"] == 'attachment; filename="bundle.zip"'
    assert response.headers["content-length"] == str(sample.stat().st_size)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "last-modified" not in response.headers
    assert "accept-ranges" not in response.headers
    assert "etag" not in response.headers
    pinned.close()


async def test_pinned_file_response_encodes_unicode_filename_with_rfc5987(sample: Path) -> None:
    """Non-Latin-1 filenames use RFC 5987 filename*=utf-8''... and stream without UnicodeEncodeError."""
    pinned = await open_pinned_file(sample, "東京.zip")
    response = pinned_file_response(pinned, media_type="application/zip")
    assert response.headers["content-disposition"] == "attachment; filename*=utf-8''%E6%9D%B1%E4%BA%AC.zip"

    sent_headers: list[tuple[bytes, bytes]] = []
    body = bytearray()

    async def receive() -> dict[str, Any]:
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            sent_headers.extend(message["headers"])
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
    await response(scope, receive, send)
    assert bytes(body) == b"reference\n"
    assert (b"content-disposition", b"attachment; filename*=utf-8''%E6%9D%B1%E4%BA%AC.zip") in sent_headers
    assert pinned.handle.closed
