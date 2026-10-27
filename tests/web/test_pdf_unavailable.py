#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Renderer outages on real Web PDF routes return useful browser errors."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from shared.services.render_pdf import RenderPdfError
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from tests.pdf_error_helpers import build_pdf_error_app
from web.config import settings
from web.dependencies import get_contest_admin_context
from web.routes import contest_admin_export as routes
from web.services.export_rate_limit import web_admin_export_rate_limit


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["clarifications", "submissions"])
@pytest.mark.parametrize("scenario", ["unconfigured", "timeout", "spool"])
async def test_records_pdf_outages_render_html(
    kind: str, scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing workers/spool/configuration give a retry page without private paths."""
    app = build_pdf_error_app("web")
    app.include_router(routes.router)
    ctx = SimpleNamespace(contest=SimpleNamespace(upcoming=False, login_slug="example"), session=AsyncMock())
    app.dependency_overrides[get_contest_admin_context] = lambda: ctx
    app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    monkeypatch.setattr(settings, "SPOOL_DIR", None if scenario == "unconfigured" else tmp_path)
    monkeypatch.setattr(
        routes, "build_contest_records_spec", AsyncMock(return_value=RenderJobSpec(RenderTemplate.CONTEST_RECORDS))
    )
    waiter = AsyncMock(
        side_effect=OSError("/private/spool")
        if scenario == "spool"
        else RenderPdfError("The PDF is still being generated.")
    )
    monkeypatch.setattr(routes, "ensure_render_pdf", waiter)
    url = f"/c/example/admin/export/{kind}.pdf"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(url, headers={"accept": "text/html"})
    assert response.status_code == 503
    assert 'id="backend-error-title"' in response.text
    assert "PDF temporarily unavailable" in response.text
    assert f'href="{url}"' in response.text
    assert "/private/spool" not in response.text
    if scenario == "unconfigured":
        assert "PDF rendering is not configured." in response.text
        waiter.assert_not_awaited()
    else:
        assert response.headers["retry-after"] == "5"
        ctx.session.rollback.assert_awaited_once()
