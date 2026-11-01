#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""HTML outage regressions for the remaining renderer-backed route families."""

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import ASGITransport, AsyncClient

from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user, require_arena_user
from arena.dependencies.export_rate_limit import arena_teacher_report_rate_limit
from arena.dependencies.problem_export_rate_limit import arena_problem_export_rate_limit
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.services.problem_print_service import ProblemPrintError
from arena.services.problem_set_report_print_service import ProblemSetReportPrintError
from arena.services.submission_evolution_print_service import EvolutionPrintError
from shared.enumerations import ArenaRole, RoleEnum
from shared.services.render_pdf import RenderPdfError
from tests.pdf_error_helpers import build_pdf_error_app
from web.dependencies import get_contest_context
from web.services.export_rate_limit import web_admin_export_rate_limit, web_contest_report_rate_limit


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["unconfigured", "worker", "spool"])
@pytest.mark.parametrize(
    "family", ["contest_reports", "problem_print", "problem_sets_report", "problem_sets_evolution"]
)
async def test_each_pdf_route_family_renders_browser_outages(
    family: str, scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bare HTTPException regression in any PDF family must fail an HTML assertion."""
    module = "web" if family == "contest_reports" else "arena"
    route = import_module(f"{module}.routes.{family}")
    app = build_pdf_error_app(module)
    app.include_router(route.router)
    app.state.valkey_runtime = object()
    session = AsyncMock()
    viewer = SimpleNamespace(id="teacher", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_arena_user] = lambda: viewer
    app.dependency_overrides[require_arena_user] = lambda: viewer
    for dependency in (
        arena_teacher_report_rate_limit,
        arena_problem_export_rate_limit,
        arena_user_read_rate_limit,
        web_admin_export_rate_limit,
        web_contest_report_rate_limit,
    ):
        app.dependency_overrides[dependency] = lambda: None
    monkeypatch.setattr(route.settings, "SPOOL_DIR", None if scenario == "unconfigured" else tmp_path)
    if family == "contest_reports":
        ctx = SimpleNamespace(
            contest=SimpleNamespace(upcoming=False, login_slug="example"),
            actor=SimpleNamespace(role=RoleEnum.ADMIN),
            session=session,
        )
        app.dependency_overrides[get_contest_context] = lambda: ctx
        monkeypatch.setattr(route, "_report_context", AsyncMock(return_value={"report": {"total_submissions": 1}}))
        spec_builder, ensure, error = "build_contest_report_spec", "ensure_render_pdf", RenderPdfError
        url = "/c/example/stats/pdf"
    elif family == "problem_print":
        monkeypatch.setattr(route, "get_enabled_problem_by_number", AsyncMock(return_value=(object(), None)))
        monkeypatch.setattr(route, "build_problem_print_spec", AsyncMock(return_value=object()))
        spec_builder, ensure, error = "", "ensure_problem_pdf", ProblemPrintError
        url = "/problems/12/print"
    elif family == "problem_sets_report":
        monkeypatch.setattr(
            route, "require_problem_set_manager", AsyncMock(return_value=(viewer, SimpleNamespace(name="Class")))
        )
        monkeypatch.setattr(route.arena_problem_set_management_service, "build_teacher_problem_set_report", AsyncMock())
        spec_builder, ensure, error = "build_report_print_spec", "ensure_report_pdf", ProblemSetReportPrintError
        url = "/classes/class-1/problem-sets/set-1/report/print"
    else:
        monkeypatch.setattr(
            route,
            "_load_evolution",
            AsyncMock(return_value=(viewer, SimpleNamespace(name="Class"), "Student", object())),
        )
        spec_builder, ensure, error = "build_evolution_print_spec", "ensure_evolution_pdf", EvolutionPrintError
        url = "/classes/class-1/problem-sets/set-1/report/student/student-1/problems/problem-1/evolution/print"
    if spec_builder:
        monkeypatch.setattr(route, spec_builder, Mock(return_value=object()))
    waiter = AsyncMock(side_effect=OSError("/private/spool") if scenario == "spool" else error("Try again shortly."))
    monkeypatch.setattr(route, ensure, waiter)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(url, headers={"accept": "text/html"})
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/html")
    assert "PDF temporarily unavailable" in response.text
    assert f'href="{url}"' in response.text
    assert "/private/spool" not in response.text
    if scenario == "unconfigured":
        waiter.assert_not_awaited()
        assert "retry-after" not in response.headers
    else:
        assert response.headers["retry-after"] == "5"
        session.rollback.assert_awaited_once()
