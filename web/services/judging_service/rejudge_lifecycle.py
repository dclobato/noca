#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Announcements and pending state for contest rejudge actions."""

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.db_schema import pending_rejudges
from shared.services.scoreboard_projection import ordinal_to_label
from web.models import Contest, ContestEvent, Problem
from web.models._base import _utcnow
from web.services.clarification_service.announcements import write_announcement
from web.services.contest_event_service import record_contest_event
from web.services.contest_event_service.writer import update_rejudge_announcements


async def _announce(session: AsyncSession, contest: Contest, problem: Problem, *, complete: bool, now: datetime) -> str:
    """Write a problem-scoped message without exposing submission or team data."""
    label = ordinal_to_label(problem.ordinal)
    message = (
        f"Rejudging for problem {label} is complete. A rejudge can change any verdict, including Accepted."
        if complete
        else f"Rejudging has started for problem {label}. A rejudge can change any verdict, including Accepted."
    )
    clarification = await write_announcement(
        session, contest, problem_id=problem.id, announcement=message, author_id=None, now=now
    )
    return clarification.id


async def announce_started(
    session: AsyncSession,
    contest: Contest,
    start: ContestEvent | None,
    problems: Iterable[Problem],
) -> None:
    """Link the uncommitted start event to all of its problem announcements."""
    if start is None:
        return
    ordered = sorted({problem.id: problem for problem in problems}.values(), key=lambda p: (p.ordinal, p.id))
    if not ordered:
        return
    references = [
        {
            "problem_id": problem.id,
            "clarification_id": await _announce(session, contest, problem, complete=False, now=start.created_at),
        }
        for problem in ordered
    ]
    update_rejudge_announcements(start, references)
    if start.kind != ContestEventKind.JUDGING_FIX_STARTED:
        await session.execute(
            insert(pending_rejudges),
            [{"event_id": start.id, "problem_id": problem.id} for problem in ordered],
        )


async def record_rejudge_completion(
    session: AsyncSession, contest: Contest, problem: Problem, start: ContestEvent, *, now: datetime | None = None
) -> None:
    """Publish and link a completion atomically with settlement."""
    now = _utcnow() if now is None else now
    fix = start.kind == ContestEventKind.JUDGING_FIX_STARTED
    clarification_id = await _announce(session, contest, problem, complete=True, now=now)
    completed = await record_contest_event(
        session,
        contest,
        ContestEventKind.JUDGING_FIX_COMPLETED if fix else ContestEventKind.REJUDGE_COMPLETED,
        actor=None,
        problem_id=problem.id,
        reason_category=ContestEventReasonCategory(start.reason_category) if start.reason_category else None,
        reason=start.reason if fix else None,
        public=start.payload["public"] if fix else None,
        caused_by=start,
        clarification_id=clarification_id,
        now=now,
    )
    if completed is None:
        raise RuntimeError("A rejudge completion must belong to a contest that has started.")
