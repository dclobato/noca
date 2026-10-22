#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena compression negotiates JSON/HTML and leaves live streams untouched."""

import gzip
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from httpx import ASGITransport, AsyncClient
from starlette.middleware.gzip import GZipMiddleware


def test_arena_registers_gzip_with_the_expected_settings() -> None:
    """Check the real entry point, without running its lifespan or workers."""
    from arena.main import app

    middleware = next(item for item in app.user_middleware if item.cls is GZipMiddleware)
    assert middleware.kwargs == {"minimum_size": 1000, "compresslevel": 6}


@pytest.mark.parametrize("kind", ["json", "html"])
async def test_large_responses_negotiate_gzip_without_losing_private_headers(kind: str) -> None:
    """Wire bytes decompress exactly to the identity response."""
    app = FastAPI()
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)

    @app.get("/")
    async def large() -> Response:
        response = (
            JSONResponse({"text": "similarity " * 1000}) if kind == "json" else HTMLResponse("similarity " * 1000)
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        plain = await client.get("/", headers={"Accept-Encoding": "identity"})
        async with client.stream("GET", "/", headers={"Accept-Encoding": "gzip"}) as response:
            wire = b"".join([chunk async for chunk in response.aiter_raw()])
            assert response.headers["content-encoding"] == "gzip"
            assert response.headers["vary"] == "Accept-Encoding"
            assert response.headers["cache-control"] == "private, no-store"
    assert "content-encoding" not in plain.headers
    assert gzip.decompress(wire) == plain.content
    assert len(wire) < len(plain.content)


async def test_small_and_preencoded_responses_bypass_gzip() -> None:
    """Avoid compressing tiny bodies or compressing an encoded response twice."""
    app = FastAPI()
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    @app.get("/{kind}")
    async def body(kind: str) -> Response:
        if kind == "encoded":
            return Response(b"already-encoded", headers={"Content-Encoding": "br"})
        return Response(b"tiny")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        small = await client.get("/small", headers={"Accept-Encoding": "gzip"})
        async with client.stream("GET", "/encoded", headers={"Accept-Encoding": "gzip"}) as encoded:
            assert encoded.headers["content-encoding"] == "br"
            assert b"".join([chunk async for chunk in encoded.aiter_raw()]) == b"already-encoded"
    assert "content-encoding" not in small.headers and small.content == b"tiny"


async def test_sse_chunks_reach_the_client_without_buffering_or_encoding() -> None:
    """An ASGI send observes the first event before the generator advances."""
    sent: list[dict] = []

    async def events() -> AsyncIterator[bytes]:
        yield b"data: first\n\n"
        assert any(message.get("body") == b"data: first\n\n" for message in sent)
        yield b"data: second\n\n"

    async def endpoint(scope: dict, receive: object, send: object) -> None:
        response = StreamingResponse(events(), media_type="text/event-stream")
        await response(scope, receive, send)

    async def receive() -> dict:
        return {"type": "http.request", "body": b""}

    async def send(message: dict) -> None:
        sent.append(message)

    app = GZipMiddleware(endpoint, minimum_size=1)
    await app(
        {"type": "http", "method": "GET", "headers": [(b"accept-encoding", b"gzip")], "asgi": {"spec_version": "2.4"}},
        receive,
        send,
    )
    headers = dict(sent[0]["headers"])
    assert b"content-encoding" not in headers
    assert [item["body"] for item in sent[1:]] == [b"data: first\n\n", b"data: second\n\n", b""]
