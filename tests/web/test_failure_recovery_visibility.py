#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Silence, freeze and internal diagnostics stay hidden from teams and the public after a batch recovery (#366)."""

from __future__ import annotations

from dataclasses import fields

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus, Verdict
from tests.web.test_contest_dashboard_solved_problems import _BASE_TIME, _make_problem
from tests.web.test_failure_recovery_service import REASON
from tests.web.test_judging_service import _make_language, _make_submission_with_judgment
from tests.web.test_scoreboard_route import _build_app
from tests.web.test_team_result_visibility import _Runtime
from web.dependencies import ContestContext
from web.models import Contest, Submission, SubmissionJudgment, User
from web.routes import contest_submissions_listing
from web.services.assorted_utils import contest_minutes, contest_verdict_badge_class, format_site_identity
from web.services.judging_service.failure_recovery_confirm import confirm_recovery_batch
from web.services.judging_service.failure_recovery_prepare import prepare_recovery_batch
from web.services.judging_service.failure_selection import FailureFilters
from web.services.scoreboard import ScoreboardService
from web.services.submission_service import list_submissions
from web.services.team_result_visibility import TeamSubmissionResult, team_submission_views
from web.template_globals import register_template_globals

pytestmark = pytest.mark.asyncio

# Strings that exist only in staff-facing records. A team page must never carry any of them.
DIAGNOSTICS = ("pool exhausted", "disk mismatch", "retry_exhausted", "failure_recovery", "Recovery batch", REASON)


async def _failed_runs(
    session: AsyncSession, contest: Contest, team: User, admin: User
) -> tuple[Submission, Submission, Submission]:
    """One failed submission before the silence cutoff, one failed and one held after it."""
    contest.start_time = _BASE_TIME
    contest.stop_updating_scoreboard = 2
    contest.stop_answers_after = 3
    contest.duration_minutes = 300
    contest.release_scoreboard_after_end = False
    language = await _make_language(session)
    submissions = []
    for ordinal, (minutes, held, error) in enumerate(
        ((2, False, "pool exhausted"), (4, False, "disk mismatch"), (4, True, None)), start=1
    ):
        problem = await _make_problem(session, contest, ordinal=ordinal, title=f"Problem {ordinal}", color="#aabbcc")
        submission, judgment = await _make_submission_with_judgment(
            session,
            problem=problem,
            team=team,
            language=language,
            status=JudgmentStatus.QUEUED if held else JudgmentStatus.FAILED,
            timestamp_minutes=minutes,
        )
        judgment.error_message = error
        if held:
            judgment.held_at = _BASE_TIME
            judgment.hold_reason = "retry_exhausted"
        submissions.append(submission)
    await session.flush()
    return submissions[0], submissions[1], submissions[2]


async def _team_views(session: AsyncSession, contest: Contest, team: User) -> dict[str, TeamSubmissionResult]:
    loaded = await list_submissions(session, contest, team)
    views, _ = await team_submission_views(session, contest, loaded)
    return views


async def test_batch_recovery_keeps_silence_and_hides_diagnostics_from_the_team(
    session: AsyncSession, running_contest: Contest, team_user: User, admin_user: User
) -> None:
    before_run, silenced_failed, silenced_held = await _failed_runs(session, running_contest, team_user, admin_user)
    ctx = ContestContext(contest=running_contest, session=session, actor=team_user)
    board_before = (await ScoreboardService().compute_standings(running_contest, "public", session)).standings
    views_before = await _team_views(session, running_contest, team_user)
    # Post-silence submissions are already masked as in-progress, whatever their internal state.
    assert views_before[silenced_failed.id] == TeamSubmissionResult(JudgmentStatus.JUDGING, None)
    assert views_before[silenced_held.id] == TeamSubmissionResult(JudgmentStatus.JUDGING, None)

    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    outcome = await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=REASON)
    assert len(outcome.successors) == 3
    await session.commit()
    # SQLite returns naive datetimes: reload so the original and the new judgment compare like in production.
    ids = (before_run.id, silenced_failed.id, silenced_held.id)
    session.expire_all()
    for obj in (running_contest, team_user, admin_user):
        await session.refresh(obj)

    views_after = await _team_views(session, running_contest, team_user)
    # The silenced submissions look exactly as before: recovery reveals nothing about them, nor their new state.
    assert views_after[ids[1]] == views_before[ids[1]]
    assert views_after[ids[2]] == views_before[ids[2]]
    # The earlier submission shows only a status (the replacement is queued), never a verdict or diagnostic.
    assert views_after[ids[0]] == TeamSubmissionResult(JudgmentStatus.QUEUED, None)
    assert {field.name for field in fields(TeamSubmissionResult)} == {"status", "final_verdict", "autojudge_verdict"}
    assert all(view.final_verdict is None and view.autojudge_verdict is None for view in views_after.values())
    # A queued replacement is pending without any penalty or solve on the public board.
    board_after = (await ScoreboardService().compute_standings(running_contest, "public", session)).standings
    assert board_after == board_before

    app = _build_app(ctx)
    register_template_globals(app.state.templates)
    app.state.templates.env.globals.update(
        format_site_identity=format_site_identity,
        contest_verdict_badge_class=contest_verdict_badge_class,
        contest_minutes=contest_minutes,
        Verdict=Verdict,
        JudgmentStatus=JudgmentStatus,
        judgmentstatus_labels={},
        judgmentstatus_badge_classes={},
    )
    app.include_router(contest_submissions_listing.router)
    app.state.valkey_runtime = _Runtime()

    @app.get("/c/{slug}/submissions/events", name="contest_submissions_events")
    @app.get("/c/{slug}/submissions/submit", name="contest_submissions_submit")
    @app.get("/c/{slug}/submissions/{submission_id}/source", name="submission_source_download")
    async def _stub() -> dict[str, str]:
        return {}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get(f"/c/{running_contest.login_slug}/submissions/")
        partial = await client.get(f"/c/{running_contest.login_slug}/submissions/list")
    for response in (page, partial):
        assert response.status_code == 200
        for secret in DIAGNOSTICS:
            assert secret not in response.text
    assert 'data-judgment-status="JUDGING"' in page.text and 'data-judgment-status="QUEUED"' in page.text
    # The internal judgment rows really do carry those staff-only values.
    stored = (await session.scalars(select(SubmissionJudgment))).all()
    assert any(row.error_message == "disk mismatch" for row in stored)
    assert any(row.hold_reason == "retry_exhausted" for row in stored)
