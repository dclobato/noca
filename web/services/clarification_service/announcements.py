#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Construct public, answered clarification announcements."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.timing import compute_timestamp_seconds
from web.models._base import _utcnow
from web.models.clarification import Clarification
from web.models.contest import Contest
from web.models.problem import Problem


async def require_contest_problem(session: AsyncSession, contest: Contest, problem_id: str | None) -> None:
    """Validate that *problem_id*, when given, belongs to *contest*.

    Args:
        session: Active database session.
        contest: Contest the problem must belong to.
        problem_id: Problem identifier, or ``None`` for a general clarification.

    Raises:
        ValueError: If the problem does not belong to the contest.
    """
    if problem_id is None:
        return
    result = await session.execute(select(Problem).where(Problem.id == problem_id, Problem.contest_id == contest.id))
    if result.scalar_one_or_none() is None:
        raise ValueError(f"Problem '{problem_id}' not found in contest '{contest.id}'.")


async def write_announcement(
    session: AsyncSession,
    contest: Contest,
    *,
    problem_id: str | None,
    announcement: str,
    author_id: str | None,
    now: datetime | None = None,
) -> Clarification:
    """Write an answered announcement in the caller's transaction."""
    if author_id is None and problem_id is None:
        raise ValueError("A system announcement requires a problem.")
    await require_contest_problem(session, contest, problem_id)
    moment = now if now is not None else _utcnow()
    elapsed = compute_timestamp_seconds(contest.start_time, moment)
    clarification = Clarification(
        team_id=author_id,
        judge_id=author_id,
        problem_id=problem_id,
        question="Announcement",
        answer=announcement.strip(),
        is_contest_public=True,
        is_announcement=True,
        created_at=moment,
        created_timestamp_seconds=elapsed,
        answered_at=moment,
        answered_timestamp_seconds=elapsed,
    )
    session.add(clarification)
    await session.flush()
    return clarification
