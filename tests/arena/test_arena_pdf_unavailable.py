#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Editorial PDF outages exercise the real route and illustrated error page."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.dependencies.problem_export_rate_limit import arena_problem_export_rate_limit
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.routes import problem_editorial as routes
from arena.services.problem_browse_service import AuthorInfo
from arena.services.problem_print_service import ProblemPrintError
from shared.enumerations import ArenaEditorialReleasePolicy, ArenaRole
from tests.arena.test_problem_print import _problem
from tests.pdf_error_helpers import build_pdf_error_app


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["unconfigured", "worker", "spool"])
async def test_editorial_pdf_outages_render_the_5xx_capybara(
    scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The issue's editorial failure shows a specific 503 with a working retry link."""
    app = build_pdf_error_app("arena")
    app.include_router(routes.router)
    session = AsyncMock()
    viewer = SimpleNamespace(id="reader", role=ArenaRole.ARENA_USER, can_edit=False)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[require_arena_user] = lambda: viewer
    app.dependency_overrides[arena_problem_export_rate_limit] = lambda: None
    app.dependency_overrides[arena_user_read_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    problem = _problem(editorial="# Solution")
    problem.editorial_release_policy = ArenaEditorialReleasePolicy.ALWAYS
    author = AuthorInfo("Ada", None, "BR", None)
    monkeypatch.setattr(
        routes.problem_browse_service, "get_enabled_problem_by_number", AsyncMock(return_value=(problem, author))
    )
    monkeypatch.setattr(settings, "SPOOL_DIR", None if scenario == "unconfigured" else tmp_path)
    waiter = AsyncMock(
        side_effect=OSError("/private/spool") if scenario == "spool" else ProblemPrintError("Worker unavailable")
    )
    monkeypatch.setattr(routes, "ensure_problem_pdf", waiter)
    url = "/problems/12/editorial/print"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(url, headers={"accept": "text/html"})
    assert response.status_code == 503
    assert 'id="arena-backend-error-title"' in response.text
    assert "PDF temporarily unavailable" in response.text
    assert "/static/img/500.webp" in response.text
    assert f'href="{url}"' in response.text
    assert "/private/spool" not in response.text
    if scenario == "unconfigured":
        assert "PDF rendering is not configured." in response.text
        waiter.assert_not_awaited()
    else:
        assert "The editorial PDF is temporarily unavailable." in response.text
        assert response.headers["retry-after"] == "5"
        session.rollback.assert_awaited_once()
