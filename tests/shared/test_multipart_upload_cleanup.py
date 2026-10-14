#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Multipart uploads release partial buffers and disk files on disconnect."""

import os
from tempfile import SpooledTemporaryFile
from typing import Annotated, Any

import pytest
import starlette.formparsers as formparsers
from fastapi import FastAPI, File, UploadFile
from starlette.types import Message, Scope

from shared.services.multipart_file_size import MultipartFileSizeLimitMiddleware, MultipartFileSizeRule


@pytest.mark.parametrize(
    ("path", "field_name"),
    [("/admin/problems/import", "package"), ("/c/cleanup/admin/problems/import", "zip_file")],
)
@pytest.mark.parametrize("file_bytes", [128, 2 * 1024 * 1024])
@pytest.mark.parametrize("disconnect", [True, False])
async def test_upload_files_close_before_request_returns(
    monkeypatch: pytest.MonkeyPatch, path: str, field_name: str, file_bytes: int, disconnect: bool
) -> None:
    """Both completed and partial parts close even while references remain alive."""
    files: list[SpooledTemporaryFile[bytes]] = []
    disk_descriptors: list[int] = []
    original = formparsers.SpooledTemporaryFile

    def track_temporary_file(*args: Any, **kwargs: Any) -> SpooledTemporaryFile[bytes]:
        """Keep files alive so finalizers cannot make a cleanup bug pass."""
        upload = original(*args, **kwargs)
        files.append(upload)
        return upload

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", track_temporary_file)
    app = FastAPI()
    app.add_middleware(
        MultipartFileSizeLimitMiddleware,
        rules=(MultipartFileSizeRule(path_pattern=path, max_file_size=4 * 1024 * 1024, label="Package"),),
    )
    route_called = False

    @app.post(path)
    async def import_package(package: Annotated[UploadFile, File(alias=field_name)]) -> dict[str, bool]:
        """Represent import business logic, which requires a complete body."""
        nonlocal route_called
        route_called = True
        assert len(await package.read()) == file_bytes
        return {"ok": True}

    body = (
        b'--cleanup\r\nContent-Disposition: form-data; name="extra"; filename="extra.txt"\r\n\r\n'
        b"completed file\r\n--cleanup\r\n"
        + f'Content-Disposition: form-data; name="{field_name}"; filename="problem.zip"\r\n\r\n'.encode()
        + b"x" * file_bytes
    )
    messages: list[Message] = [{"type": "http.request", "body": body, "more_body": True}]
    if disconnect:
        messages.append({"type": "http.disconnect"})
    else:
        messages.append({"type": "http.request", "body": b"\r\n--cleanup--\r\n", "more_body": False})

    async def receive() -> Message:
        """Inspect allocated disk descriptors before ending the upload."""
        if len(messages) == 1 and file_bytes > formparsers.MultiPartParser.spool_max_size:
            disk_descriptors.append(files[-1].fileno())
        return messages.pop(0)

    sent: list[Message] = []

    async def send(message: Message) -> None:
        """Collect the response without a network connection."""
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"multipart/form-data; boundary=cleanup")],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
    }
    await app(scope, receive, send)

    assert sent[0]["status"] == (400 if disconnect else 200)
    assert route_called is not disconnect
    assert len(files) == 2
    assert all(upload.closed for upload in files)
    for descriptor in disk_descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)
