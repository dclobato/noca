#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The UberAdmin page showing the effective problem authoring templates."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.web.test_inactive_contest_routes import _build_app
from web.config import settings
from web.dependencies import get_uberadmin
from web.routes.uberadmin_problem_templates import router as uberadmin_problem_templates_router
from web.services.problem_templates import validate_problem_template_overrides, web_problem_templates


async def _fake_uberadmin() -> SimpleNamespace:
    """Return the minimum UberAdmin object the dashboard templates read."""
    return SimpleNamespace(id=1, username="uber", fullname="Uber Admin", is_enabled=True)


@pytest.fixture
def override_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point Web at an empty override directory, with a fresh registry on both sides."""
    root = tmp_path / "problem_template_overrides"
    root.mkdir()
    monkeypatch.setattr(settings, "PROBLEM_TEMPLATE_OVERRIDE_DIR", root)
    web_problem_templates.cache_clear()
    yield root
    web_problem_templates.cache_clear()


@pytest.mark.asyncio
async def test_page_lists_every_template_and_its_source(session: AsyncSession, override_root: Path) -> None:
    """Each file is named, with the override marked where one is in use."""
    (override_root / "statement.pt.md").write_text("#### Entrada\n\nNosso modelo.\n", encoding="utf-8")
    app, _auth = _build_app(session)
    app.dependency_overrides[get_uberadmin] = _fake_uberadmin

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/uberadmin/problem-templates")

    assert response.status_code == 200
    assert "guidelines.es.md" in response.text
    assert "editorial.en.md" in response.text
    assert "Override in use" in response.text
    assert "Nosso modelo." in response.text


@pytest.mark.asyncio
async def test_page_is_refused_without_the_uberadmin_guard(session: AsyncSession, override_root: Path) -> None:
    """The guard runs in the request path."""
    app, _auth = _build_app(session)

    async def _reject() -> None:
        raise HTTPException(status_code=403)

    app.dependency_overrides[get_uberadmin] = _reject
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/uberadmin/problem-templates")

    assert response.status_code == 403


def test_the_page_is_read_only() -> None:
    """No write path reaches the override directory from the admin surface."""
    routes = [route for route in uberadmin_problem_templates_router.routes if isinstance(route, APIRoute)]

    assert [route.methods for route in routes] == [{"GET"}]
    assert all(any(dep.call is get_uberadmin for dep in route.dependant.dependencies) for route in routes)


def test_startup_check_reads_the_configured_directory(override_root: Path) -> None:
    """Web refuses to start on an invalid file in its configured directory."""
    (override_root / "statement.xx.md").write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match=r"statement\.xx\.md"):
        validate_problem_template_overrides()
