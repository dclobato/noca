#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest adapter for the shared expected-output limit advisory."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.output_limit_advisory import (
    OutputLimitAdvisory,
    ResolvedOutputLimit,
    output_limit_advisories,
)
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy, output_policy_for
from web.config import settings
from web.models.problem import Problem, ProblemTestCase
from web.services.problem_service.language_limits import effective_limits_for_language, get_language_limits_map


async def assess_problem_output_limits(
    session: AsyncSession,
    problem: Problem,
    *,
    output_sizes: Sequence[int | None] | None = None,
) -> tuple[OutputLimitAdvisory, ...]:
    """Assess a Contest problem using its resolved per-language limits.

    Only a problem whose cases require an expected output is assessed. An
    interactive case has none, and an output checker's reference output is
    opaque to NOCA: it is not what the contestant must print, so its size says
    nothing about the stdout limit.
    """
    if output_policy_for(problem.validator_type) is not TestCaseOutputPolicy.REQUIRED:
        return ()
    if output_sizes is None:
        result = await session.execute(
            select(ProblemTestCase.output_size_bytes)
            .where(ProblemTestCase.problem_id == problem.id)
            .order_by(ProblemTestCase.ordinal)
        )
        output_sizes = list(result.scalars())
    overrides = await get_language_limits_map(session, problem)
    limits = [ResolvedOutputLimit(None, problem.output_limit_in_bytes)]
    limits.extend(
        ResolvedOutputLimit(language_id, effective_limits_for_language(problem, override).output_limit_in_bytes)
        for language_id, override in overrides.items()
    )
    return output_limit_advisories(
        output_sizes,
        limits,
        global_ceiling_bytes=settings.OUTPUT_LIMIT_BYTES,
        interactive=False,
    )
