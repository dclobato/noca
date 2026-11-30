#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""An inline checker edit racing a reorder keeps its own reference output (#382).

The edit request loads the problem and its cases, then another request reorders
the cases and commits, and only then does the edit take the problem-row lock.
The edit must plan from the rows as they are under the lock: planning from the
instances it loaded earlier would park and restore files by stale ordinals and
hand the edited case the other case's reference output.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shared.enumerations import ProblemValidatorType
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy
from shared.services.testcase_files import get_testcase_path, save_testcase_files, save_testcase_reference
from shared.services.testcase_pending_ops import PendingTestCaseOps, inline_edit_content
from web.config import settings
from web.models.contest import Contest
from web.models.problem import Problem, ProblemTestCase
from web.services.problem_case_actions import apply_case_action
from web.services.problem_service import get_problem_in_contest


async def _checker_problem(
    session: AsyncSession, contest: Contest, references: tuple[bytes | None, bytes | None]
) -> str:
    problem = Problem(
        contest_id=contest.id,
        title="Race",
        ordinal=1,
        color="#123456",
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    session.add(problem)
    await session.flush()
    for ordinal, (data, reference) in enumerate(zip((b"A-in\n", b"B-in\n"), references, strict=True), start=1):
        in_size, out_size = save_testcase_files(problem.id, ordinal, data, b"example", settings.PROBLEM_TESTCASE_DIR)
        reference_size = (
            save_testcase_reference(problem.id, ordinal, reference, settings.PROBLEM_TESTCASE_DIR)
            if reference is not None
            else None
        )
        session.add(
            ProblemTestCase(
                problem_id=problem.id,
                ordinal=ordinal,
                is_sample=False,
                input_size_bytes=in_size,
                output_size_bytes=out_size,
                reference_size_bytes=reference_size,
            )
        )
    await session.commit()
    return problem.id


def _file(problem_id: str, ordinal: int, ext: str) -> bytes | None:
    path = get_testcase_path(problem_id, ordinal, ext, settings.PROBLEM_TESTCASE_DIR)
    return path.read_bytes() if path.exists() else None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "references",
    [(b"A-ref\n", b"B-ref\n"), (b"", b"B-ref\n"), (None, b"B-ref\n")],
    ids=["present", "present-empty", "absent"],
)
async def test_an_edit_planned_before_a_reorder_keeps_its_own_reference(
    engine: AsyncEngine,
    session: AsyncSession,
    running_contest: Contest,
    references: tuple[bytes | None, bytes | None],
) -> None:
    problem_id = await _checker_problem(session, running_contest, references)

    # The edit request loads everything it will use, and its transaction ends.
    problem = await get_problem_in_contest(session, running_contest, problem_id)
    assert problem is not None
    case_a = next(case for case in problem.test_cases if case.ordinal == 1)
    case_b = next(case for case in problem.test_cases if case.ordinal == 2)
    await session.commit()

    # Another request swaps A and B and commits first.
    async with async_sessionmaker(engine, expire_on_commit=False)() as other:
        other_problem = await get_problem_in_contest(other, running_contest, problem_id)
        assert other_problem is not None
        await apply_case_action(
            other,
            other_problem,
            PendingTestCaseOps(order=(case_b.id, case_a.id)),
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
        )

    # The edit, still holding A as ordinal 1, now applies.
    edit = inline_edit_content(
        input_text="A-new\n",
        output_text="",
        explanation="",
        is_sample=False,
        output_policy=TestCaseOutputPolicy.OPTIONAL,
    )
    await apply_case_action(
        session,
        problem,
        PendingTestCaseOps(replacements={case_a.id: edit}),
        testcase_dir=settings.PROBLEM_TESTCASE_DIR,
    )

    # A is ordinal 2 now: new input, its own reference. B is untouched at ordinal 1.
    assert _file(problem_id, 2, "in") == b"A-new\n"
    assert _file(problem_id, 2, "ref") == references[0]
    assert _file(problem_id, 1, "in") == b"B-in\n"
    assert _file(problem_id, 1, "ref") == b"B-ref\n"
