#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker diagnostics on the Arena submission detail page (#15).

Who sees what is decided from persisted rows only, never from request
parameters:

* a viewer with authority over the submission's problem -- an Arena admin, or
  a ``can_edit`` user who owns the problem, the same rule the problem's checker
  routes apply -- sees every retained attempt with full details;
* any other viewer the page already admits (the submitter, a teacher in a
  validated report context, a similarity reviewer) sees only the checker's
  clean feedback for the case judging stopped on, and a generic message in
  place of an internal checker failure's staff summary.

This module adds no access: the detail route decides who may open the page.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from shared.db_schema.arena import (
    arena_problems,
    arena_submission_output_checker_attempts,
    arena_submission_test_results,
)
from shared.enumerations import ArenaRole, JudgmentStatus, ProblemValidatorType
from shared.services.checker_attempt_view import clean_feedback, load_checker_attempts, stopping_case_ordinal


@dataclass(frozen=True)
class ArenaCheckerView:
    """What the detail page shows of one judgment's output checker.

    Attributes:
        context: Template keys: ``checker_attempts`` and
            ``checker_stopping_ordinal`` for a viewer who manages the problem,
            ``checker_feedback`` (possibly ``None``) for anyone else; empty
            outside checker problems.
        mask_failure_message: Replace the judgment's error message with the
            generic internal-failure text for this viewer.
    """

    context: dict[str, Any] = field(default_factory=dict)
    mask_failure_message: bool = False


def manages_problem(viewer: ArenaUser, owner_id: str | None) -> bool:
    """Return whether ``viewer`` has authority over a problem owned by ``owner_id``.

    Mirrors ``require_arena_problem_editor`` plus ``admin_problem_service.get_problem``:
    admins manage every problem; a ``can_edit`` user manages the problems they own.

    Args:
        viewer: The authenticated Arena user.
        owner_id: The problem's persisted owner.

    Returns:
        bool: True for an admin, or a ``can_edit`` owner of the problem.
    """
    if viewer.role == ArenaRole.ARENA_ADMIN.value:
        return True
    return bool(viewer.can_edit) and owner_id is not None and owner_id == viewer.id


async def _stopping_ordinal(session: AsyncSession, judgment_id: str) -> tuple[int | None, bool]:
    """Return the judgment's stopping case and whether its checker failed there.

    Args:
        session: Open Arena session.
        judgment_id: The judgment shown.

    Returns:
        The stopping case's ordinal (``None`` without results), and whether
        that case's result records an internal checker failure.
    """
    rows = (
        await session.execute(
            # The judgment-time ordinal, never the case's current one: a case moved
            # or deleted since then must not re-label the run (#14).
            select(arena_submission_test_results.c.test_case_ordinal, arena_submission_test_results.c.verdict).where(
                arena_submission_test_results.c.judgment_id == judgment_id
            )
        )
    ).all()
    results = [(row.test_case_ordinal, row.verdict) for row in rows]
    ordinal = stopping_case_ordinal(results)
    internal = any(case == ordinal and verdict is None for case, verdict in results)
    return ordinal, internal


async def build_checker_view(
    session: AsyncSession,
    *,
    viewer: ArenaUser,
    problem_id: str,
    judgment_id: str | None,
    judgment_status: str | None,
    final_verdict: str | None,
    held_at: datetime | None,
) -> ArenaCheckerView:
    """Build the detail page's output-checker view for ``viewer``.

    Args:
        session: Open Arena session.
        viewer: The viewer the detail route admitted.
        problem_id: The submission's problem.
        judgment_id: The active judgment, or ``None`` before one exists.
        judgment_status: Its status.
        final_verdict: Its verdict, or ``None``.
        held_at: When it was held for operator repair, if it was.

    Returns:
        ArenaCheckerView: The template keys and the masking decision.
    """
    problem = (
        await session.execute(
            select(arena_problems.c.validator_type, arena_problems.c.owner_id).where(arena_problems.c.id == problem_id)
        )
    ).one_or_none()
    if problem is None or ProblemValidatorType(problem.validator_type) is not ProblemValidatorType.OUTPUT_CHECKER:
        return ArenaCheckerView()
    if judgment_id is None:
        return ArenaCheckerView()
    manager = manages_problem(viewer, problem.owner_id)
    ordinal, case_failed = await _stopping_ordinal(session, judgment_id)
    internal_failure = case_failed or judgment_status == JudgmentStatus.FAILED.value
    attempts = await load_checker_attempts(
        session, arena_submission_output_checker_attempts, "judgment_id", judgment_id
    )
    if manager:
        return ArenaCheckerView({"checker_attempts": attempts, "checker_stopping_ordinal": ordinal})
    feedback = None
    if judgment_status == JudgmentStatus.DONE.value and final_verdict is not None and held_at is None:
        candidate = clean_feedback(attempts, ordinal)
        if candidate is not None and candidate.checker_verdict == str(final_verdict):
            feedback = candidate
    return ArenaCheckerView({"checker_feedback": feedback}, mask_failure_message=internal_failure)
