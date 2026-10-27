#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PDF exception dispatch, real error pages, and retained API contracts."""

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from shared.pdf_errors import PdfUnavailableError
from tests.pdf_error_helpers import build_pdf_error_app


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["web", "arena"])
@pytest.mark.parametrize(
    "headers,html",
    [
        ({"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}, True),
        ({"accept": "application/json"}, False),
        ({"accept": "*/*"}, False),
        ({}, False),
        ({"accept": "text/html", "X-Requested-With": "XMLHttpRequest"}, False),
    ],
)
async def test_pdf_errors_use_real_pages_and_preserve_api_responses(
    module: str, headers: dict[str, str], html: bool
) -> None:
    """Specific PDF handlers win over HTTP handlers without losing safe details."""
    app = build_pdf_error_app(module)
    detail = "The editorial PDF is temporarily unavailable. Try again <soon>."

    @app.get("/__pdf_failure")
    async def failure() -> None:
        """Simulate a safe, application-authored PDF failure."""
        raise PdfUnavailableError(detail, headers={"Retry-After": "5", "Cache-Control": "private, no-store"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/__pdf_failure?site=1", headers=headers)
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.headers["cache-control"] == "private, no-store"
    if html:
        assert response.headers["content-type"].startswith("text/html")
        assert "PDF temporarily unavailable" in response.text
        assert "Try again &lt;soon&gt;." in response.text
        assert 'href="/__pdf_failure?site=1"' in response.text
        assert "Try again</a>" in response.text
        if module == "arena":
            assert 'id="arena-backend-error-title"' in response.text
            assert "/static/img/500.webp" in response.text
            assert "/static/img/404.webp" not in response.text
        else:
            assert 'id="backend-error-title"' in response.text
            assert "View contests" in response.text
    else:
        assert response.headers["content-type"] == "application/json"
        assert response.json() == {"detail": detail}


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["web", "arena"])
async def test_unrelated_service_errors_keep_the_existing_contract(module: str) -> None:
    """Opting PDF errors into HTML leaves ordinary HTTP 503 errors alone."""
    app = build_pdf_error_app(module)

    @app.get("/__other_failure")
    async def failure() -> None:
        """Simulate an unrelated unavailable resource."""
        raise HTTPException(503, "Archive cache is not configured.", headers={"Retry-After": "10"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/__other_failure", headers={"accept": "text/html"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Archive cache is not configured."}
    assert response.headers["retry-after"] == "10"


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["web", "arena"])
async def test_missing_templates_still_return_a_retryable_html_error(module: str) -> None:
    """A template failure cannot turn an expected PDF outage into a 500."""
    app = build_pdf_error_app(module)
    setattr(app.state, "templates" if module == "web" else "arena_templates", None)

    @app.get("/__pdf_failure")
    async def failure() -> None:
        """Simulate an outage while templates are unavailable."""
        raise PdfUnavailableError("Try again <soon>.", headers={"Retry-After": "5"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/__pdf_failure", headers={"accept": "text/html"})
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/html")
    assert "Try again &lt;soon&gt;." in response.text
    assert "<soon>" not in response.text
    assert response.headers["retry-after"] == "5"


@pytest.mark.asyncio
@pytest.mark.parametrize("unexpected", [False, True])
async def test_web_backend_pages_render_with_the_real_flash_context(unexpected: bool) -> None:
    """The shared Web context also supports existing database and unexpected errors."""
    app = build_pdf_error_app("web")

    @app.get("/__backend_failure")
    async def failure() -> None:
        """Simulate a backend error whose diagnostics must remain private."""
        if unexpected:
            raise RuntimeError("private diagnostic")
        raise ConnectionError("private diagnostic")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/__backend_failure", headers={"accept": "text/html"})
    assert response.status_code == (500 if unexpected else 503)
    assert 'id="backend-error-title"' in response.text
    assert "View contests" in response.text
    assert "private diagnostic" not in response.text
