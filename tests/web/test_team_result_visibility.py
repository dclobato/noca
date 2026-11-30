#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Submission-time cutoffs agree across public boards and private team views."""

import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from valkey.asyncio import Valkey

from animator.services.contest_feed_service import build_snapshot, build_snapshot_response, load_enabled_contest
from shared.db_schema import problems, submission_judgments
from shared.enumerations import JudgmentStatus, Verdict
from tests.web.test_contest_dashboard_solved_problems import (
    _BASE_TIME,
    _make_judged_submission,
    _make_language,
    _make_problem,
)
from tests.web.test_scoreboard_route import _build_app
from web.dependencies import ContestContext
from web.models.contest import Contest
from web.models.submission import Submission
from web.models.users import User
from web.routes import contest_submissions_listing
from web.routes.generaluser_dashboard import _build_submissions_without_verdict_count, _build_team_solved_problems
from web.services.assorted_utils import contest_minutes, contest_verdict_badge_class, format_site_identity
from web.services.scoreboard import ScoreboardService
from web.services.submission_service import list_submissions
from web.services.team_result_visibility import team_submission_views
from web.template_globals import register_template_globals

pytestmark = pytest.mark.asyncio


class _Runtime:
    """Minimal cache and review-lock client for isolated route rendering."""

    is_available = False

    async def get(self, key: str) -> None:
        """Treat every key as a cache miss."""
        return None

    async def mget(self, keys: list[str]) -> list[None]:
        """No submission has a review lock in these requests."""
        return [None for _ in keys]


async def _scenario(session: AsyncSession, contest: Contest, team: User) -> list[Submission]:
    """Create submissions around both cutoffs, all finalized after full silence."""
    contest.start_time = _BASE_TIME
    contest.stop_updating_scoreboard = 2
    contest.stop_answers_after = 3
    contest.duration_minutes = 300
    contest.release_scoreboard_after_end = False
    contest.animator_enabled = True
    language = await _make_language(session)
    submissions = []
    for ordinal, submitted in enumerate((119, 150, 180, 181), start=1):
        problem = await _make_problem(session, contest, ordinal=ordinal, title=f"Problem {ordinal}", color="#aabbcc")
        submission = await _make_judged_submission(
            session, problem=problem, team=team, language=language, seconds=submitted, verdict=Verdict.AC
        )
        await session.refresh(submission, ["judgments"])
        for judgment in submission.judgments:
            await session.refresh(judgment, ["final_verdict"])
            # Completion time is deliberately later than both cutoffs.
            await session.execute(
                update(submission_judgments)
                .where(submission_judgments.c.id == judgment.id)
                .values(finished_at=_BASE_TIME + timedelta(seconds=240))
            )
        submissions.append(submission)
    await session.flush()
    return submissions


async def test_late_verdicts_follow_submission_cutoffs_and_public_boards_agree(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    """An earlier submission can settle during silence on both boards and team views."""
    submissions = await _scenario(session, running_contest, team_user)
    ctx = ContestContext(contest=running_contest, session=session, actor=team_user)
    public = await ScoreboardService().compute_standings(running_contest, "public", session)
    record = await load_enabled_contest(session, running_contest.login_slug)
    assert record is not None
    animator = await build_snapshot(session, record)
    assert public.standings == animator.standings
    web_row = next(row for row in public.standings if row.team_id == team_user.id)
    assert web_row.problems_solved == 1
    presentation = await build_snapshot_response(session, record)
    animator_row = next(row for row in presentation.standings if row.team_id == team_user.id)
    assert animator_row.problems_solved == web_row.problems_solved
    for label in ("B", "C", "D"):
        assert web_row.problems[label].is_pending is False
        assert animator_row.problems[label].is_pending is True
    assert [(row.label, row.is_first_solve) for row in await _build_team_solved_problems(ctx, team_user.id)] == [
        ("A", True),
        ("B", True),
        ("C", True),
    ]
    assert await _build_submissions_without_verdict_count(ctx, team_user.id) == 1
    loaded = await list_submissions(session, running_contest, team_user)
    views, first = await team_submission_views(session, running_contest, loaded)
    assert all(views[sub.id].final_verdict == Verdict.AC for sub in submissions[:3])
    assert views[submissions[3].id].final_verdict is None
    assert all(row.autojudge_verdict is None for row in views.values())
    assert first == {sub.id for sub in submissions[:3]}

    # A release flag cannot bypass silence while the contest still runs.
    running_contest.release_scoreboard_after_end = True
    from unittest.mock import patch

    import web.models.contest as contest_module

    with patch.object(contest_module, "_match_datetime_kind", return_value=_BASE_TIME + timedelta(seconds=240)):
        unreleased, _ = await team_submission_views(session, running_contest, loaded)
        assert unreleased[submissions[3].id].final_verdict is None
    assert len(await _build_team_solved_problems(ctx, team_user.id)) == 4
    assert await _build_submissions_without_verdict_count(ctx, team_user.id) == 0
    released, _ = await team_submission_views(session, running_contest, loaded)
    assert all(row.final_verdict == Verdict.AC for row in released.values())


async def test_team_projection_withholds_old_generation(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """A verdict for an old generation is absent from both the row and first solves."""
    submission = (await _scenario(session, running_contest, team_user))[0]
    await session.execute(update(problems).where(problems.c.id == submission.problem_id).values(artifact_generation=2))
    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.submission_id == submission.id)
        .values(test_data_generation=1)
    )
    loaded = await list_submissions(session, running_contest, team_user)
    refreshed = next(item for item in loaded if item.id == submission.id)
    await session.refresh(refreshed.problem, attribute_names=["artifact_generation"])
    for judgment in refreshed.judgments:
        await session.refresh(judgment, attribute_names=["test_data_generation"])
    views, first = await team_submission_views(session, running_contest, loaded)
    assert views[submission.id].final_verdict is None
    assert submission.id not in first


@pytest.mark.parametrize("path", ["/", "/list"])
async def test_submissions_html_and_spoofed_filters_hide_only_post_silence_results(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    path: str,
) -> None:
    """Both endpoints retain hidden rows and remove their outcome attributes."""
    submissions = await _scenario(session, running_contest, team_user)
    ctx = ContestContext(contest=running_contest, session=session, actor=team_user)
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
        """Provide ancillary route names needed by the real Submissions template."""
        return {}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(
            f"/c/{running_contest.login_slug}/submissions{path}",
            params={"filter_autojudge": "WA", "filter_final_verdict": "WA", "filter_team_id": "another-team"},
        )
    assert response.status_code == 200
    for submission in submissions:
        row = re.search(rf'<tr id="{submission.id}".*?</tr>', response.text, re.DOTALL)
        assert row is not None
        assert 'data-autojudge=""' in row[0]
        if submission.timestamp_seconds <= 180:
            assert 'data-final-verdict="AC"' in row[0]
        else:
            assert 'data-final-verdict=""' in row[0]
            assert 'data-judgment-status="JUDGING"' in row[0]
            assert ">AC<" not in row[0]


async def test_hidden_result_changes_do_not_change_private_counters_or_shelf(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    """AC-to-WA changes on hidden submissions cannot be probed through dashboard data."""
    submissions = await _scenario(session, running_contest, team_user)
    ctx = ContestContext(contest=running_contest, session=session, actor=team_user)
    before = await _build_team_solved_problems(ctx, team_user.id)
    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.submission_id == submissions[-1].id)
        .values(final_verdict="WA")
    )
    assert await _build_team_solved_problems(ctx, team_user.id) == before
    assert await _build_submissions_without_verdict_count(ctx, team_user.id) == 1


async def test_valkey_outage_does_not_change_public_result_visibility(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    valkey_client: Valkey,
) -> None:
    """Warm, empty, and unavailable caches apply the identical public cutoff."""
    await _scenario(session, running_contest, team_user)
    service = ScoreboardService()
    cold = await service.get_cached_or_compute(running_contest, "public", session, valkey_client)
    warm = await service.get_cached_or_compute(running_contest, "public", session, valkey_client)
    assert warm == cold
    unavailable = SimpleNamespace(
        get=AsyncMock(side_effect=ConnectionError("offline")),
        set=AsyncMock(side_effect=ConnectionError("offline")),
    )
    offline = await service.get_cached_or_compute(running_contest, "public", session, unavailable)
    assert offline.standings == warm.standings
    assert offline.problems == warm.problems
    assert offline.is_frozen == warm.is_frozen
