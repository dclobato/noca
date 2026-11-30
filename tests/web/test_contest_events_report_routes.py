#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authorization, filters and PDF of the Contest events report (#391)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.enumerations import RoleEnum
from shared.services.render_spool import RenderTemplate
from tests.web._contest_admin_test_support import actor_token, admin_on, build_contest_admin_app
from web.config import settings
from web.dependencies import get_contest_context
from web.models import Contest, Problem, UberAdmin, User
from web.routes import contest_events_report as events_routes
from web.routes import contest_reports
from web.services.contest_event_service import record_contest_event
from web.services.contest_event_service.report import EventRow
from web.services.export_rate_limit import web_admin_export_rate_limit, web_contest_report_rate_limit

_ROW = EventRow(
    id="e1",
    time="00:30:00",
    minutes=30,
    kind="REJUDGE",
    kind_label="Rejudge",
    actor="Admin (admin)",
    problem="A — P",
    team="Team A (team_a)",
    category="Other",
    reason="asked",
    summary="Rejudge of a judgment that was WA",
    staff_only=False,
    caused_by_id=None,
)


def _override_app(role: RoleEnum, *, upcoming: bool = False) -> tuple[FastAPI, SimpleNamespace]:
    contest = SimpleNamespace(id="c1", contest_name="Contest", login_slug="example", upcoming=upcoming)
    ctx = SimpleNamespace(contest=contest, actor=SimpleNamespace(role=role), session=AsyncMock())
    app = FastAPI()
    app.include_router(contest_reports.router)
    app.dependency_overrides[get_contest_context] = lambda: ctx
    app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
    app.dependency_overrides[web_contest_report_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    return app, ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [RoleEnum.TEAM, RoleEnum.STAFF, RoleEnum.USER])
@pytest.mark.parametrize("path", ["/c/example/stats/events", "/c/example/stats/events/pdf"])
async def test_non_staff_roles_are_refused_before_any_read_or_render(
    role: RoleEnum, path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Teams, staff and spectators never see the report, even when its PDF is already cached."""
    app, _ = _override_app(role)
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    cached = tmp_path / "cached.pdf"
    cached.write_bytes(b"%PDF-cached")
    rows = AsyncMock(return_value=[_ROW])
    render = AsyncMock(return_value=cached)
    monkeypatch.setattr(events_routes, "build_event_rows", rows)
    monkeypatch.setattr(events_routes, "ensure_render_pdf", render)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(path)
    assert response.status_code == 403
    rows.assert_not_awaited()
    render.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [RoleEnum.ADMIN, RoleEnum.JUDGE, RoleEnum.UBERADMIN])
async def test_pdf_builds_the_events_job_and_releases_the_session_first(
    role: RoleEnum, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, ctx = _override_app(role)
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    monkeypatch.setattr(events_routes, "get_contest_problems", AsyncMock(return_value=[]))
    rows = AsyncMock(return_value=[_ROW])
    monkeypatch.setattr(events_routes, "build_event_rows", rows)
    pdf = tmp_path / "events.pdf"
    pdf.write_bytes(b"%PDF-events")

    async def wait(*args: object, **kwargs: object) -> Path:
        ctx.session.rollback.assert_awaited_once()
        spec = args[2]
        assert spec.template is RenderTemplate.CONTEST_EVENTS
        assert spec.data["rows"][0]["summary"] == _ROW.summary
        assert spec.fields["filters"] == "Rejudge"
        return pdf

    monkeypatch.setattr(events_routes, "ensure_render_pdf", wait)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/c/example/stats/events/pdf?kind=REJUDGE&kind=BOGUS")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert rows.await_args.kwargs["kinds"] == [ContestEventKind.REJUDGE]


@pytest.mark.asyncio
async def test_pdf_is_refused_before_the_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _override_app(RoleEnum.ADMIN, upcoming=True)
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/c/example/stats/events/pdf")
    assert response.status_code == 403


async def _get(session: AsyncSession, contest: Contest, actor: User, path: str):  # type: ignore[no-untyped-def]
    app, auth_service = build_contest_admin_app(session, routers=(contest_reports.router,))
    app.dependency_overrides[web_contest_report_rate_limit] = lambda: None
    await session.commit()
    token = actor_token(auth_service, username=actor.username, contest_id=actor.contest_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("noca_access_token", token)
        return await client.get(path, follow_redirects=False)


async def test_page_lists_staff_events_with_filters(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    contest_problem: Problem,
    team_user: User,
) -> None:
    """Admins see staff-only rows (marked), teams and reasons; the kind filter narrows them."""
    admin = await admin_on(session, running_contest, uberadmin, "admin_events")
    await record_contest_event(
        session,
        running_contest,
        ContestEventKind.VERDICT_OVERRIDE,
        actor=admin,
        staff={"original_verdict": "WA", "new_verdict": "AC"},
        reason="Broken test 4",
        problem_id=contest_problem.id,
        team_id=team_user.id,
    )
    await record_contest_event(
        session,
        running_contest,
        ContestEventKind.REJUDGE_LIMIT_BATCH,
        actor=admin,
        public={"language": "all", "queued_count": 2},
        reason_category=ContestEventReasonCategory.LIMITS,
        problem_id=contest_problem.id,
    )
    response = await _get(session, running_contest, admin, f"/c/{running_contest.login_slug}/stats/events")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    body = response.text
    assert "Verdict override" in body and "Staff only" in body and "Broken test 4" in body
    assert "Team A (team_a)" in body and "Rejudge after a limit change" in body

    filtered = await _get(
        session, running_contest, admin, f"/c/{running_contest.login_slug}/stats/events?kind=REJUDGE_LIMIT_BATCH"
    )
    assert "Rejudge after a limit change" in filtered.text and "Broken test 4" not in filtered.text


async def test_a_session_of_another_contest_never_reaches_the_report(
    session: AsyncSession,
    running_contest: Contest,
    stopped_contest: Contest,
    uberadmin: UberAdmin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An admin of one contest is redirected away from another contest's report without data."""
    admin = await admin_on(session, running_contest, uberadmin, "admin_other")
    rows = AsyncMock(return_value=[_ROW])
    monkeypatch.setattr(events_routes, "build_event_rows", rows)
    response = await _get(session, stopped_contest, admin, f"/c/{stopped_contest.login_slug}/stats/events")
    assert response.status_code in {302, 303, 307}
    assert response.headers["location"].endswith("/contests")
    assert _ROW.summary not in response.text
    rows.assert_not_awaited()


def test_stats_and_export_pages_link_the_report() -> None:
    root = Path(__file__).resolve().parents[2] / "web" / "template" / "admin"
    assert "contest_events_report" in (root / "stats.html").read_text(encoding="utf-8")
    assert "contest_events_report_pdf" in (root / "export.html").read_text(encoding="utf-8")
