#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""An Arena inline checker edit racing a reorder keeps its own reference output (#382).

The edit request loads the problem (its cases eagerly) and the edited case, then
another request reorders the cases and commits, and only then does the edit take
the problem-row lock. Planning from the instances loaded before the lock would
park and restore files by stale ordinals.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from arena.config import settings as arena_settings
from arena.services import admin_problem_service, admin_problem_tc_service
from arena.services.admin_problem_case_actions import apply_case_action
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy
from shared.services.testcase_files import get_testcase_path
from shared.services.testcase_pending_ops import PendingTestCaseOps, inline_edit_content
from tests.arena._admin_problem_app import create_user


async def _checker_problem(session: AsyncSession, owner_id: str, reference_a: bytes | None) -> str:
    problem = await admin_problem_service.create_problem(
        session,
        caller_id=owner_id,
        title="Race",
        source=None,
        hide_author_show_source=False,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="stmt",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        category_ids=[],
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    writers = []
    for data in ("A-in\n", "B-in\n"):
        _case, write_files = await admin_problem_tc_service.create_testcase(
            session,
            problem,
            input_content=data,
            output_content="",
            is_sample=False,
            testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
        )
        writers.append(write_files)
    await session.commit()
    for write_files in writers:
        write_files()
    directory = arena_settings.PROBLEM_TESTCASE_DIR
    a_out = get_testcase_path(problem.id, 1, "ref", directory)
    if reference_a is None:
        a_out.unlink(missing_ok=True)
    else:
        a_out.write_bytes(reference_a)
    get_testcase_path(problem.id, 2, "ref", directory).write_bytes(b"B-ref\n")
    return problem.id


def _file(problem_id: str, ordinal: int, ext: str) -> bytes | None:
    path = get_testcase_path(problem_id, ordinal, ext, arena_settings.PROBLEM_TESTCASE_DIR)
    return path.read_bytes() if path.exists() else None


@pytest.mark.asyncio
@pytest.mark.parametrize("reference_a", [b"A-ref\n", b"", None], ids=["present", "present-empty", "absent"])
async def test_an_edit_planned_before_a_reorder_keeps_its_own_reference(
    engine: AsyncEngine, session: AsyncSession, reference_a: bytes | None
) -> None:
    owner = await create_user(session, email="arena-race@test.example", role=ArenaRole.ARENA_ADMIN)
    problem_id = await _checker_problem(session, owner.id, reference_a)

    # The edit request loads everything it will use, and its transaction ends.
    problem = await admin_problem_service.get_problem(session, problem_id, caller_id=owner.id, is_admin=True)
    assert problem is not None
    case_a = next(case for case in problem.test_cases if case.ordinal == 1)
    case_b = next(case for case in problem.test_cases if case.ordinal == 2)
    edited = await admin_problem_tc_service.get_testcase(session, case_a.id, problem_id=problem_id)
    assert edited is not None and edited.ordinal == 1
    await session.commit()

    # Another request swaps A and B and commits first.
    async with async_sessionmaker(engine, expire_on_commit=False)() as other:
        other_problem = await admin_problem_service.get_problem(other, problem_id, caller_id=owner.id, is_admin=True)
        assert other_problem is not None
        await apply_case_action(
            other,
            other_problem,
            PendingTestCaseOps(order=(case_b.id, case_a.id)),
            testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
        )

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
        testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
    )

    assert _file(problem_id, 2, "in") == b"A-new\n"
    assert _file(problem_id, 2, "ref") == reference_a
    assert _file(problem_id, 1, "in") == b"B-in\n"
    assert _file(problem_id, 1, "ref") == b"B-ref\n"
