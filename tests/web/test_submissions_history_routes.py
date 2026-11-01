#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""History PDFs preserve existing permissions, links, and renderer retry semantics."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from shared.enumerations import RoleEnum
from shared.services.render_pdf import RenderPdfError
from web import dependencies
from web.config import settings
from web.routes import contest_admin_export as routes
from web.services.export_rate_limit import web_admin_export_rate_limit


@pytest.mark.parametrize("role", list(RoleEnum))
@pytest.mark.parametrize("base", ["", "https://configured.test/prefix/"])
async def test_history_pdf_roles_links_and_release(
    role: RoleEnum,
    base: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the existing administrative roles can fetch real results, regardless of freeze."""
    contest = SimpleNamespace(login_slug="example", contest_name="Example", upcoming=False, id="contest")
    session = AsyncMock()
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[dependencies.get_contest_by_slug] = lambda: contest
    app.dependency_overrides[dependencies.get_db] = lambda: session
    app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    monkeypatch.setattr(dependencies, "get_actor_from_token", AsyncMock(return_value=SimpleNamespace(role=role)))
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    monkeypatch.setattr(settings, "WEB_URL_BASE", base)
    snapshot = AsyncMock(return_value={"rows": [{"id": "run"}], "totals": {}})
    monkeypatch.setattr(routes, "get_submissions_history_data", snapshot)
    path = tmp_path / "history.pdf"
    path.write_bytes(b"%PDF-history")

    async def wait(*args: object, **kwargs: object) -> Path:
        session.rollback.assert_awaited_once()
        spec = args[2]
        assert spec.data["rows"][0]["url"] == (base.rstrip("/") or "http://test") + "/c/example/submissions/run/review"
        return path

    waiter = AsyncMock(side_effect=wait)
    monkeypatch.setattr(routes, "ensure_render_pdf", waiter)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/c/example/admin/export/submissions-history.pdf")
    assert response.status_code == (200 if role in {RoleEnum.ADMIN, RoleEnum.UBERADMIN} else 403)
    if response.status_code == 200:
        assert response.content == path.read_bytes()
        assert response.headers["cache-control"] == "private, no-store"
        assert "example-submissions-history.pdf" in response.headers["content-disposition"]
    else:
        snapshot.assert_not_awaited()
        waiter.assert_not_awaited()


@pytest.mark.parametrize("scenario", ["upcoming", "disabled", "timeout", "spool"])
async def test_history_start_gate_and_renderer_errors(
    scenario: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new report exposes the same bounded wait and safe retry response."""
    app = FastAPI()
    app.include_router(routes.router)
    ctx = SimpleNamespace(
        contest=SimpleNamespace(
            login_slug="example", contest_name="Example", id="contest", upcoming=scenario == "upcoming"
        ),
        session=AsyncMock(),
    )
    app.dependency_overrides[dependencies.get_contest_admin_context] = lambda: ctx
    app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    monkeypatch.setattr(settings, "SPOOL_DIR", None if scenario == "disabled" else tmp_path)
    snapshot = AsyncMock(return_value={"rows": [], "totals": {}})
    monkeypatch.setattr(routes, "get_submissions_history_data", snapshot)
    waiter = AsyncMock(
        side_effect=OSError("private spool path") if scenario == "spool" else RenderPdfError("Still rendering")
    )
    monkeypatch.setattr(routes, "ensure_render_pdf", waiter)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/c/example/admin/export/submissions-history.pdf")
    assert response.status_code == (403 if scenario == "upcoming" else 503)
    if scenario in {"upcoming", "disabled"}:
        snapshot.assert_not_awaited()
    else:
        assert response.headers["retry-after"] == "5"
        assert "private spool path" not in response.text


def test_history_uses_existing_admin_export_budget() -> None:
    """The extra PDF consumes the exact shared administrative export budget."""
    route = next(route for route in routes.router.routes if route.name == "export_submissions_history_pdf")
    assert any(dependency.dependency is web_admin_export_rate_limit for dependency in route.dependencies)
