#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena adapter for the shared expected-output limit advisory."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.models.arena_problems import ArenaProblem, ArenaTestCase
from shared.services.output_limit_advisory import (
    OutputLimitAdvisory,
    ResolvedOutputLimit,
    output_limit_advisories,
)
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy, output_policy_for


async def assess_problem_output_limits(
    session: AsyncSession,
    problem: ArenaProblem,
    *,
    output_sizes: Sequence[int | None] | None = None,
) -> tuple[OutputLimitAdvisory, ...]:
    """Assess an Arena problem against its limit and the judge ceiling.

    Only a problem whose cases require an expected output is assessed. An
    interactive case has none, and an output checker's reference output is
    opaque to NOCA: it is not what the contestant must print, so its size says
    nothing about the stdout limit.
    """
    if output_policy_for(problem.validator_type) is not TestCaseOutputPolicy.REQUIRED:
        return ()
    if output_sizes is None:
        result = await session.execute(
            select(ArenaTestCase.output_size_bytes)
            .where(ArenaTestCase.problem_id == problem.id)
            .order_by(ArenaTestCase.ordinal)
        )
        output_sizes = list(result.scalars())
    return output_limit_advisories(
        output_sizes,
        [ResolvedOutputLimit(None, problem.output_limit_in_bytes)],
        global_ceiling_bytes=settings.OUTPUT_LIMIT_BYTES,
        interactive=False,
    )
