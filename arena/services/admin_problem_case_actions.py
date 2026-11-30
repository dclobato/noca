#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Applying one Arena test-case action durably.

The Arena half of :mod:`shared.services.judgment_case_action`; its Contest
counterpart is ``web.services.problem_case_actions``. Each editor action changes
rows and files together and therefore commits both or neither -- the endpoints
this replaces committed their rows first and wrote the files afterwards.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.services.admin_problem_tc_pending import apply_materialized_cases, load_current_cases
from arena.services.admin_problem_tc_service import get_testcase, toggle_sample
from arena.services.problem_auto_disable import disable_if_unjudgeable
from arena.services.problem_output_limit_advisory import assess_problem_output_limits
from shared.enumerations import ProblemValidatorType
from shared.services.judgment_case_action import stage_case_action
from shared.services.output_limit_advisory import OutputLimitAdvisory
from shared.services.problem_editor_save import abandon_swap, lock_problem_row
from shared.services.problem_package.edit_swap import commit_with_edit_swap
from shared.services.problem_package.testcase_output_policy import output_policy_for
from shared.services.public_export_generation import bump_public_export_generation
from shared.services.testcase_pending_ops import PendingTestCaseOps


class ProblemVanished(RuntimeError):
    """The problem was deleted between loading it and locking its row."""


@dataclass(frozen=True, slots=True)
class CaseActionOutcome:
    """What a committed test-case action left behind for the author to hear about.

    Attributes:
        advisories: Output-limit advisories for the committed final case set.
        disabled_reason: Why the action disabled an enabled problem, or ``None``.
    """

    advisories: tuple[OutputLimitAdvisory, ...]
    disabled_reason: str | None = None


async def apply_case_action(
    session: AsyncSession,
    problem: ArenaProblem,
    ops: PendingTestCaseOps,
    *,
    testcase_dir: Path,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> CaseActionOutcome:
    """Apply one test-case action to rows and files in a single transaction.

    An enabled problem the action leaves unjudgeable is disabled in the same
    transaction, so it never stays published without usable judgment data.

    The cases are read *after* the row lock, never before: planning against a
    snapshot taken earlier is how two concurrent actions come to stage
    contradictory directories.

    Args:
        session: The request's session. Committed here, on success.
        problem: The problem being changed.
        ops: The action, as a one-field operation set.
        testcase_dir: The Arena test-case root.
        recheck: Runs once the row lock is held, before anything is staged, to
            re-decide from fresh rows what the caller decided before waiting for
            the lock; it refuses by raising. The routes that manage a single
            reference output pass one.

    Returns:
        CaseActionOutcome: Advisories for the committed final case set, and why
        the problem was disabled if it was.

    Raises:
        ProblemVanished: If the row disappeared before the lock was taken.
        Exception: Whatever ``recheck`` raised; nothing was staged.
        Exception: Whatever staging or the commit raised, after the staged
            directory has been dropped and the transaction rolled back.
    """
    if not await lock_problem_row(session, "arena", problem.id):
        raise ProblemVanished(problem.id)
    if recheck is not None:
        await recheck()

    swap, materialized = await stage_case_action(
        session,
        domain="arena",
        problem_id=problem.id,
        testcase_dir=testcase_dir,
        current=await load_current_cases(session, problem.id),
        ops=ops,
        output_policy=output_policy_for(problem.validator_type),
    )
    try:
        await apply_materialized_cases(session, problem, materialized)
        advisories = await assess_problem_output_limits(
            session,
            problem,
            output_sizes=[case.output_size_bytes for case in materialized],
        )
        disabled_reason = await disable_if_unjudgeable(session, problem)
    except BaseException:
        # `BaseException`, not `Exception`: AnyIO cancellation is a `BaseException`,
        # and a cancelled request that skipped this would leave a complete staging
        # tree -- a full copy of the problem's test data -- with nothing naming it.
        await abandon_swap(session, swap)
        raise
    await commit_with_edit_swap(session, swap)
    return CaseActionOutcome(advisories=advisories, disabled_reason=disabled_reason)


async def toggle_case_sample(
    session: AsyncSession, problem: ArenaProblem, case_id: str, *, testcase_dir: Path
) -> tuple[int, bool, str | None]:
    """Flip visibility with the actual case state and remove a demoted checker's output."""
    problem_id = problem.id
    if not await lock_problem_row(session, "arena", problem_id):
        raise ProblemVanished(problem_id)
    case = await get_testcase(session, case_id, problem_id=problem_id)
    if case is None:
        raise ValueError("That test case no longer exists; reload the page and try again.")
    ordinal = case.ordinal
    if problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER:
        if not case.is_sample:
            raise ValueError("Edit this test case and supply a sample output to make it public.")
        outcome = await apply_case_action(
            session, problem, PendingTestCaseOps(sample_toggles=frozenset({case_id})), testcase_dir=testcase_dir
        )
        return ordinal, False, outcome.disabled_reason
    await toggle_sample(session, case)
    is_sample = case.is_sample
    await bump_public_export_generation(session, "arena", problem_id)
    disabled_reason = await disable_if_unjudgeable(session, problem)
    await session.commit()
    return ordinal, is_sample, disabled_reason
