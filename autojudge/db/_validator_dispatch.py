#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Load a problem's validation strategy and its active validator at dispatch."""

from __future__ import annotations

from sqlalchemy import select

from autojudge.db._base import _DatabaseBase
from autojudge.types import ActiveCustomValidator, ActiveOutputChecker, CustomValidatorDispatchState
from shared.db_schema import arena_problem_custom_validators, arena_problems, problem_custom_validators, problems
from shared.enumerations import CustomValidatorActiveState, ProblemValidatorType


class _ValidatorDispatchMixin(_DatabaseBase):
    """Answer "how is this problem judged, and with which active revision"."""

    async def get_custom_validator_dispatch_state(self, domain: str, problem_id: str) -> CustomValidatorDispatchState:
        """Load the problem's stored strategy and its validator availability.

        The strategy comes from the problem row, not from the validator table, so
        a stale validator row cannot make a standard problem interactive and a
        removed source cannot make an interactive problem standard. The validator
        table is read only for a strategy that has one: the interactive revision,
        or the output checker's language and source -- all from
        one row read, so they always belong to the same revision.

        Args:
            domain: ``"contest"`` or ``"arena"`` identity domain.
            problem_id: The problem being dispatched.

        Returns:
            CustomValidatorDispatchState: The strategy and, when one applies and is
            ``VALID``, its active revision.
        """
        is_arena = domain == "arena"
        problem_table = arena_problems if is_arena else problems
        table = arena_problem_custom_validators if is_arena else problem_custom_validators

        strategy_value = (
            await self._conn.execute(select(problem_table.c.validator_type).where(problem_table.c.id == problem_id))
        ).scalar_one_or_none()
        if strategy_value is None:
            # No such problem. Treat it as standard and let the caller's own
            # missing-problem handling report it.
            return CustomValidatorDispatchState(ProblemValidatorType.STANDARD, None)
        strategy = ProblemValidatorType(strategy_value)
        if strategy is ProblemValidatorType.STANDARD:
            return CustomValidatorDispatchState(strategy, None)

        row = (
            await self._conn.execute(
                select(
                    table.c.active_language_id,
                    table.c.active_source,
                    table.c.active_state,
                ).where(table.c.problem_id == problem_id)
            )
        ).one_or_none()
        if row is None or row.active_state != CustomValidatorActiveState.VALID:
            return CustomValidatorDispatchState(strategy, None)

        if strategy is ProblemValidatorType.INTERACTIVE:
            return CustomValidatorDispatchState(
                strategy, ActiveCustomValidator(str(row.active_language_id), str(row.active_source))
            )

        return CustomValidatorDispatchState(
            strategy,
            None,
            checker=ActiveOutputChecker(str(row.active_language_id), str(row.active_source)),
        )
