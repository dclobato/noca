#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real Web/Arena routes fail fast through the shared presence gate."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.dependencies.problem_export_rate_limit import arena_problem_export_rate_limit
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.routes import problem_editorial
from arena.services.problem_browse_service import AuthorInfo
from shared.enumerations import ArenaEditorialReleasePolicy, ArenaRole
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from tests.pdf_error_helpers import build_pdf_error_app
from web.dependencies import get_contest_admin_context
from web.routes import contest_admin_export
from web.services.export_rate_limit import web_admin_export_rate_limit


def _route_app(module: str, spec: RenderJobSpec, monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, str]:
    """Mount actual routes while replacing only access/domain data, never the PDF waiter."""
    app = build_pdf_error_app(module)
    session = AsyncMock()
    if module == "web":
        app.include_router(contest_admin_export.router)
        ctx = SimpleNamespace(contest=SimpleNamespace(upcoming=False, login_slug="example"), session=session)
        app.dependency_overrides[get_contest_admin_context] = lambda: ctx
        app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
        monkeypatch.setattr(contest_admin_export, "build_contest_records_spec", AsyncMock(return_value=spec))
        return app, "/c/example/admin/export/clarifications.pdf"
    app.include_router(problem_editorial.router)
    viewer = SimpleNamespace(id="viewer", role=ArenaRole.ARENA_USER, can_edit=False)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[require_arena_user] = lambda: viewer
    app.dependency_overrides[arena_problem_export_rate_limit] = lambda: None
    app.dependency_overrides[arena_user_read_rate_limit] = lambda: None
    problem = SimpleNamespace(editorial="# Solution", editorial_release_policy=ArenaEditorialReleasePolicy.ALWAYS)
    monkeypatch.setattr(
        problem_editorial.problem_browse_service,
        "get_enabled_problem_by_number",
        AsyncMock(return_value=(problem, AuthorInfo("Ada", None, "BR", None))),
    )
    monkeypatch.setattr(problem_editorial, "build_editorial_print_spec", lambda *args, **kwargs: spec)
    return app, "/problems/12/editorial/print"


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["web", "arena"])
@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("response_format", ["html", "json", "ajax"])
async def test_routes_refuse_generation_without_presence_before_spooling(
    module: str, unknown: bool, response_format: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real service failures preserve browser, API and AJAX response contracts."""
    spec = RenderJobSpec(RenderTemplate.DOCUMENT, markdown="# Solution")
    app, url = _route_app(module, spec, monkeypatch)
    settings = contest_admin_export.settings if module == "web" else problem_editorial.settings
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    runtime = AsyncMock()
    runtime.hgetall.return_value = None if unknown else {}
    app.state.valkey_runtime = runtime
    headers = {"accept": "application/json" if response_format == "json" else "text/html"}
    if response_format == "ajax":
        headers["X-Requested-With"] = "XMLHttpRequest"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(url, headers=headers)
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    detail = (
        "The editorial PDF is temporarily unavailable."
        if module == "arena"
        else (
            "PDF rendering is temporarily unavailable. Please try again."
            if unknown
            else "The clarifications PDF cannot be generated right now. Please try again shortly."
        )
    )
    if response_format == "html":
        assert response.headers["content-type"].startswith("text/html")
        assert "PDF temporarily unavailable" in response.text
        assert detail in response.text
        assert f'href="{url}"' in response.text
        if module == "arena":
            assert "/static/img/500.webp" in response.text
    else:
        assert response.json() == {"detail": detail}
    runtime.hgetall.assert_awaited_once()
    runtime.mget.assert_not_awaited()
    runtime.eval.assert_not_awaited()
    assert not RenderSpool(tmp_path).jobs_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["web", "arena"])
async def test_routes_serve_cached_pdfs_without_a_renderer_or_valkey(
    module: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full route still returns private inline PDFs with no presence reads."""
    spec = RenderJobSpec(RenderTemplate.DOCUMENT, markdown="# Solution")
    app, url = _route_app(module, spec, monkeypatch)
    settings = contest_admin_export.settings if module == "web" else problem_editorial.settings
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    RenderSpool(tmp_path).publish_pdf(spec.render_hash, b"%PDF-cache")
    runtime = AsyncMock()
    runtime.hgetall.side_effect = AssertionError("cached PDF must not query presence")
    app.state.valkey_runtime = runtime
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(url, headers={"accept": "text/html"})
    assert response.status_code == 200
    assert response.content == b"%PDF-cache"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"].startswith("inline;")
    runtime.hgetall.assert_not_awaited()
    runtime.eval.assert_not_awaited()
