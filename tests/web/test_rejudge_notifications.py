#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest rejudge history, its active state, and system announcements."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.db_schema import submission_judgments
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.contest_rejudge_board import load_rejudge_updates, load_rejudging_labels
from tests.web.test_contest_event_writers_judging import REASON, _done
from tests.web.test_scoreboard_route import _get_scoreboard, _one_problem_snapshot
from web.models import Clarification, Contest, ContestEvent, Problem, UberAdmin, User
from web.routes import contest_score
from web.services.clarification_service import (
    count_unread_announcements,
    get_clarification,
    mark_clarification_answers_read,
)
from web.services.clarification_service.announcements import write_announcement
from web.services.judging_service import rejudge_submission
from web.services.judging_service.problem_fix import queue_problem_fix
from web.services.judging_service.rejudge_settlement import settle_ordinary_rejudges

pytestmark = pytest.mark.asyncio


async def test_ended_rejudge_announces_start_and_finality(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    contest_problem: Problem,
    team_user: User,
) -> None:
    """Normal team notification state follows a committed UberAdmin rejudge after the end."""
    running_contest.start_time = datetime.now(UTC) - timedelta(days=1)
    submission, old = await _done(session, contest_problem, team_user)
    new = await rejudge_submission(
        session, submission.id, uberadmin, running_contest, reason=REASON, expected_judgment_id=old.id
    )
    await session.commit()
    contest_id = running_contest.id
    start = await session.scalar(select(ContestEvent).where(ContestEvent.kind == ContestEventKind.REJUDGE))
    assert start is not None and start.clarification_id
    start_notice = await get_clarification(session, running_contest, start.clarification_id)
    assert start_notice and start_notice.is_announcement and start_notice.team_id is None
    assert start_notice.problem_id == contest_problem.id
    assert await count_unread_announcements(session, running_contest, team_user.id) == 1
    assert await mark_clarification_answers_read(session, running_contest, team_user, [start_notice.id]) == 1
    assert await load_rejudging_labels(session, contest_id) == {"A"}
    await settle_ordinary_rejudges(session, contest_problem.id)
    assert await load_rejudging_labels(session, contest_id) == {"A"}
    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.id == new.id)
        .values(status=JudgmentStatus.DONE, autojudge_verdict=Verdict.WA)
    )
    await settle_ordinary_rejudges(session, contest_problem.id)
    assert await load_rejudging_labels(session, contest_id) == {"A"}
    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.id == new.id)
        .values(final_verdict=Verdict.WA, test_data_generation=contest_problem.artifact_generation)
    )
    await settle_ordinary_rejudges(session, contest_problem.id)
    await settle_ordinary_rejudges(session, contest_problem.id)
    await session.commit()

    assert await load_rejudging_labels(session, contest_id) == set()
    history = await load_rejudge_updates(session, contest_id)
    assert [item.status for item in history] == ["Completed", "Started"]
    assert all(item.reason == "Other" and "UberAdmin" in item.actor for item in history)
    complete = await session.scalar(select(ContestEvent).where(ContestEvent.kind == ContestEventKind.REJUDGE_COMPLETED))
    assert complete is not None and complete.caused_by_event_id == start.id
    assert complete.clarification_id and complete.clarification_id != start_notice.id
    assert await count_unread_announcements(session, running_contest, team_user.id) == 1


async def test_zero_member_fix_is_announced_twice_atomically(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, uberadmin: UberAdmin, team_user: User
) -> None:
    """An empty fix still has two permanent linked events and team notices."""
    moment = running_contest.start_time + timedelta(seconds=42)
    await queue_problem_fix(
        session,
        running_contest,
        contest_problem,
        generation=1,
        actor=uberadmin,
        reason_category=ContestEventReasonCategory.TEST_CASES,
        reason="Correct expected output.",
        confirmed_count=0,
        now=moment,
    )
    await session.commit()
    assert await load_rejudging_labels(session, running_contest.id) == set()
    updates = await load_rejudge_updates(session, running_contest.id)
    assert [item.status for item in updates] == ["Completed", "Started"]
    assert [item.time for item in updates] == ["0:42", "0:42"]
    assert all(item.reason == "Test cases · Correct expected output." for item in updates)
    assert await count_unread_announcements(session, running_contest, team_user.id) == 2
    assert len((await session.scalars(select(Clarification).where(Clarification.team_id.is_(None)))).all()) == 2


async def test_authorless_announcement_requires_a_problem(session: AsyncSession, running_contest: Contest) -> None:
    """Reject an unscoped system notice before writing a clarification."""
    with pytest.raises(ValueError, match="requires a problem"):
        await write_announcement(
            session, running_contest, problem_id=None, announcement="Judging update", author_id=None
        )
    assert await session.scalar(select(Clarification.id)) is None


@pytest.mark.parametrize("final", [False, True])
async def test_rejudge_column_clears_and_public_history_survives(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    admin_user: User,
    contest_problem: Problem,
    final: bool,
) -> None:
    """The actual scoreboard fragment carries both the transient and permanent state."""
    if final:
        running_contest.start_time = datetime.now(UTC) - timedelta(days=1)
        running_contest.release_scoreboard_after_end = True
    submission, previous = await _done(session, contest_problem, team_user)
    current = await rejudge_submission(
        session,
        submission.id,
        admin_user,
        running_contest,
        reason=REASON,
        expected_judgment_id=previous.id,
    )
    snapshot = _one_problem_snapshot(team_user, None)
    with patch.object(contest_score._service, "get_or_compute_final", AsyncMock(return_value=snapshot)):
        active = await _get_scoreboard(team_user, session, running_contest, snapshot)
    assert "noca-rejudging-column" in active and ">Rejudging<" in active
    assert "Judging updates" in active and "Started" in active
    assert REASON not in active
    assert 'hx-target="#scoreboard-live"' in active

    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.id == current.id)
        .values(status=JudgmentStatus.DONE, final_verdict=Verdict.WA, autojudge_verdict=Verdict.WA)
    )
    await settle_ordinary_rejudges(session, contest_problem.id)
    with patch.object(contest_score._service, "get_or_compute_final", AsyncMock(return_value=snapshot)):
        complete = await _get_scoreboard(team_user, session, running_contest, snapshot)
    assert "noca-rejudging-column" not in complete
    assert "Judging updates" in complete and "Started" in complete and "Completed" in complete
