#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Central access policy for disabled and retired Arena problems."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.services.arena_problem_set_service import problem_in_any_set_for_user
from shared.db_schema.arena import (
    arena_classes,
    arena_problem_set_problems,
    arena_problem_sets,
    arena_submissions,
)
from shared.enumerations import ArenaRole


def accepts_free_practice(*, enabled: bool, retired_at: datetime | None) -> bool:
    """Report whether a problem still accepts submissions outside an assignment.

    Retirement and disablement both close free practice while leaving existing
    problem-set assignments usable.  The submission service enforces this rule
    and the problem detail page renders from it, so both read it from here
    rather than restating it.

    Args:
        enabled: The problem's ``enabled`` flag.
        retired_at: When the problem was retired, or ``None`` if it is not.

    Returns:
        bool: ``True`` when a submission with no problem set would be accepted.
    """
    return enabled and retired_at is None


async def can_view_problem(
    session: AsyncSession,
    problem: ArenaProblem,
    *,
    viewer_id: str,
    viewer_role: ArenaRole,
    viewer_can_edit: bool,
) -> bool:
    """Authorize public or historical access to one Arena problem."""
    if problem.enabled and problem.retired_at is None:
        return True
    if viewer_role == ArenaRole.ARENA_ADMIN:
        return True
    if viewer_can_edit and problem.owner_id == viewer_id:
        return True
    submitted = await session.scalar(
        select(arena_submissions.c.id)
        .where(arena_submissions.c.problem_id == problem.id, arena_submissions.c.user_id == viewer_id)
        .limit(1)
    )
    if submitted is not None:
        return True
    assigned = await session.scalar(
        select(arena_problem_sets.c.id)
        .select_from(
            arena_problem_set_problems.join(
                arena_problem_sets,
                arena_problem_set_problems.c.problem_set_id == arena_problem_sets.c.id,
            ).join(arena_classes, arena_problem_sets.c.class_id == arena_classes.c.id)
        )
        .where(
            arena_problem_set_problems.c.problem_id == problem.id,
            arena_classes.c.teacher_id == viewer_id,
        )
        .limit(1)
    )
    if assigned is not None:
        return True
    return await problem_in_any_set_for_user(session, problem_id=problem.id, user_id=viewer_id)
