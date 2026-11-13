#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Arena admin page showing the effective problem authoring templates."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from starlette.middleware.sessions import SessionMiddleware

from arena.config import settings
from arena.dependencies.admin import require_arena_admin
from arena.routes.admin_dashboard_problem_templates import router as problem_templates_router
from arena.services.problem_templates import arena_problem_templates, validate_problem_template_overrides
from tests.arena.test_arena_email_template_overrides import _fake_admin, _RecordingTemplates


@pytest.fixture
def override_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point Arena at an empty override directory, with a fresh registry on both sides."""
    root = tmp_path / "problem_template_overrides"
    root.mkdir()
    monkeypatch.setattr(settings, "PROBLEM_TEMPLATE_OVERRIDE_DIR", root)
    arena_problem_templates.cache_clear()
    yield root
    arena_problem_templates.cache_clear()


def _build_app(*, authorized: bool = True) -> tuple[FastAPI, _RecordingTemplates]:
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
    templates = _RecordingTemplates()
    app.state.arena_templates = templates
    app.include_router(problem_templates_router)
    if authorized:
        app.dependency_overrides[require_arena_admin] = _fake_admin
    else:

        async def _reject() -> None:
            raise HTTPException(status_code=403)

        app.dependency_overrides[require_arena_admin] = _reject
    return app, templates


@pytest.mark.asyncio
async def test_page_serves_every_template_with_its_source(override_root: Path) -> None:
    """The handler hands the page all nine templates, marking the override."""
    (override_root / "editorial.es.md").write_text("#### Nuestro modelo\n", encoding="utf-8")
    app, templates = _build_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/problem-templates")

    assert response.status_code == 200
    assert templates.captured["name"] == "admin/dashboard_problem_templates.html"
    context = templates.captured["context"]
    assert isinstance(context, dict)
    views = {str(view.key): view for view in context["problem_templates"]}
    assert len(views) == 9
    assert views["editorial.es"].source == "override"
    assert views["editorial.es"].text == "#### Nuestro modelo\n"
    assert views["statement.en"].source == "default"


@pytest.mark.asyncio
async def test_page_is_refused_without_the_admin_guard(override_root: Path) -> None:
    """The guard runs in the request path."""
    app, _templates = _build_app(authorized=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/problem-templates")

    assert response.status_code == 403


def test_the_page_is_read_only() -> None:
    """No write path reaches the override directory from the admin surface."""
    routes = [route for route in problem_templates_router.routes if isinstance(route, APIRoute)]

    assert [route.methods for route in routes] == [{"GET"}]
    assert all(any(dep.call is require_arena_admin for dep in route.dependant.dependencies) for route in routes)


def test_startup_check_reads_the_configured_directory(override_root: Path) -> None:
    """Arena refuses to start on an invalid file in its configured directory."""
    (override_root / "guidelines.pt.md").write_bytes(b"\xff")

    with pytest.raises(ValueError, match=r"guidelines\.pt\.md"):
        validate_problem_template_overrides()
