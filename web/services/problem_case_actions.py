#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Applying one Contest test-case action durably.

Each editor action -- replace this case, delete that one, add these, reorder them
-- changes rows and files together, so each commits both or neither. The shared
half of that lives in :mod:`shared.services.judgment_case_action`; this is the
Contest half, which knows the ORM.

Its Arena counterpart is ``arena.services.admin_problem_case_actions``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from filecmp import cmp
from pathlib import Path

import anyio
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.judgment_case_action import stage_case_action
from shared.services.output_limit_advisory import OutputLimitAdvisory
from shared.services.problem_editor_save import abandon_swap, lock_problem_row
from shared.services.problem_package.edit_swap import commit_with_edit_swap
from shared.services.problem_package.staging import hidden_sibling
from shared.services.problem_package.testcase_output_policy import output_policy_for
from shared.services.testcase_files import get_problem_testcase_dir
from shared.services.testcase_pending_ops import PendingTestCaseOps
from shared.services.testcase_save_plan import MaterializedCase
from web.models.problem import Problem
from web.services.problem_edit_save import apply_materialized_cases, load_current_cases
from web.services.problem_output_limit_advisory import assess_problem_output_limits


class ProblemVanished(RuntimeError):
    """The problem was deleted between loading it and locking its row."""


async def apply_case_action(
    session: AsyncSession,
    problem: Problem,
    ops: PendingTestCaseOps,
    *,
    testcase_dir: Path,
    recheck: Callable[[], Awaitable[None]] | None = None,
    before_apply: Callable[[int], Awaitable[None]] | None = None,
    before_commit: Callable[[], Awaitable[None]] | None = None,
) -> tuple[OutputLimitAdvisory, ...]:
    """Apply one test-case action to rows and files in a single transaction.

    The problem's cases are read *after* the row lock is taken, never before: an
    action that planned against a snapshot from before the lock would stage a
    directory built from data another action has already replaced.

    Args:
        session: The request's session. Committed here, on success.
        problem: The problem being changed.
        ops: The action, as a one-field operation set.
        testcase_dir: The Contest test-case root.
        recheck: Runs once the row lock is held, before anything is staged, to
            re-decide from fresh rows what the caller decided before waiting for
            the lock; it refuses by raising. The routes that manage a single
            reference output pass one.

    Returns:
        tuple[OutputLimitAdvisory, ...]: Advisories for the committed final case set.

    Raises:
        ProblemVanished: If the row disappeared before the lock was taken.
        Exception: Whatever ``recheck`` raised; nothing was staged.
        Exception: Whatever staging or the commit raised, after the staged
            directory has been dropped and the transaction rolled back.
    """
    if not await lock_problem_row(session, "contest", problem.id):
        raise ProblemVanished(problem.id)
    if recheck is not None:
        await recheck()
    await session.refresh(problem, attribute_names=["test_cases"])

    savepoint = await session.begin_nested() if before_apply is not None else None
    try:
        swap, materialized = await stage_case_action(
            session,
            domain="contest",
            problem_id=problem.id,
            testcase_dir=testcase_dir,
            current=await load_current_cases(session, problem.id),
            ops=ops,
            output_policy=output_policy_for(problem.validator_type),
        )
    except BaseException:
        if savepoint is not None:
            with anyio.CancelScope(shield=True):
                await savepoint.rollback()
        raise
    try:
        if savepoint is not None:
            live = get_problem_testcase_dir(problem.id, testcase_dir)
            if _same_case_rows(problem, materialized) and await anyio.to_thread.run_sync(
                _same_case_files, live, hidden_sibling(live, swap.token)
            ):
                with anyio.CancelScope(shield=True):
                    await savepoint.rollback()
                    await anyio.to_thread.run_sync(swap.cleanup)
                return ()
            await savepoint.commit()
        if before_apply is not None:
            await before_apply(swap.expected_generation)
        await apply_materialized_cases(session, problem, materialized)
        advisories = await assess_problem_output_limits(
            session,
            problem,
            output_sizes=[case.output_size_bytes for case in materialized],
        )
    except BaseException:
        # `BaseException`, not `Exception`: AnyIO cancellation is a `BaseException`,
        # and a cancelled request that skipped this would leave a complete staging
        # tree -- a full copy of the problem's test data -- with nothing naming it.
        await abandon_swap(session, swap)
        raise
    if before_commit is None:
        await commit_with_edit_swap(session, swap)
    else:
        await commit_with_edit_swap(session, swap, before_commit=before_commit)
    return advisories


def _same_case_rows(problem: Problem, materialized: list[MaterializedCase]) -> bool:
    """Check whether staging altered any case identity or persisted metadata."""
    if len(problem.test_cases) != len(materialized):
        return False
    by_id = {case.id: case for case in problem.test_cases}
    for case in materialized:
        plan = case.plan
        live = by_id.get(plan.source_id) if plan.source_id is not None else None
        if live is None or (
            live.ordinal != plan.ordinal
            or live.is_sample != plan.is_sample
            or (plan.set_explanation and live.explanation != plan.explanation)
            or (live.input_size_bytes, live.output_size_bytes, live.reference_size_bytes)
            != (case.input_size_bytes, case.output_size_bytes, case.reference_size_bytes)
        ):
            return False
    return True


def _same_case_files(live: Path, staged: Path) -> bool:
    """Compare staged files to current files, short-circuiting unchanged hardlinks."""
    if not live.is_dir():
        return False
    live_names = {path.name for path in live.iterdir() if path.is_file()}
    staged_names = {path.name for path in staged.iterdir() if path.is_file()}
    return live_names == staged_names and all(
        (live / name).samefile(staged / name) or cmp(live / name, staged / name, shallow=False) for name in live_names
    )
