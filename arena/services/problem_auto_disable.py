#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Keeping an enabled Arena problem judgeable.

Enabling is gated on judgment data, but that data is edited on pages that apply
every action immediately, so an enabled problem could lose its last test case or
its validator and stay enabled -- visible and assignable, yet refusing every
submission. Each such edit calls :func:`disable_if_unjudgeable` in its own
transaction instead, and the problem stays disabled until an author explicitly
enables it again through the same gate.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.services import admin_problem_interaction_service, admin_problem_tc_service
from shared.enumerations import ProblemValidatorType


async def judgment_data_error(session: AsyncSession, problem: ArenaProblem) -> str | None:
    """Return why the problem's judgment data cannot judge submissions, or ``None``.

    Args:
        session: Active async session; pending changes are flushed by the query.
        problem: Problem whose stored validation strategy is authoritative.

    Returns:
        str | None: An operator-facing reason, or ``None`` when judgeable.
    """
    error = await admin_problem_tc_service.judgeability_error_for(session, problem)
    if error is None and problem.validator_type is ProblemValidatorType.INTERACTIVE:
        error = await admin_problem_interaction_service.interactive_testcase_error(session, problem.id)
    return error


async def disable_if_unjudgeable(session: AsyncSession, problem: ArenaProblem) -> str | None:
    """Disable an enabled problem whose judgment data no longer judges submissions.

    Call it after the judgment-data change and before its commit, so the change
    and the disable land together or not at all.

    Args:
        session: The session holding the uncommitted judgment-data change.
        problem: The problem that was changed.

    Returns:
        str | None: Why the problem was disabled, or ``None`` if it was left alone.
    """
    if not problem.enabled:
        return None
    error = await judgment_data_error(session, problem)
    if error is not None:
        problem.enabled = False
    return error
