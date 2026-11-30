#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""What a rejudged checker job stages after a reference-only change (#13).

A confirmed "Rejudge all" queues jobs that read the published test data when
they start. These tests change one case's reference through the real Arena case
action, then read the job-start snapshot -- directly, and through the real Arena
job loop -- and build the checker's ``/data`` file set from it: the job sees the
new canonical reference, or no reference after a removal, and the case's input
byte for byte.
"""

from __future__ import annotations

import io
import tarfile
from typing import Any
from unittest.mock import AsyncMock

import pytest
from _autojudge_db_seeds import _make_arena_user
from _testcase_edit_helpers import CaseSet, domain_case_root, write_case_files
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from test_output_checker_jobs import _EXECUTOR, _LIMITS, _REGISTRY, AC, _run, _Scripted, _valkey

from arena.models.arena_problems import ArenaProblem, ArenaTestCase
from arena.services.admin_problem_case_actions import apply_case_action
from autojudge import arena_submission_job, checker_case
from autojudge.checker_runner import CheckerAttemptResult
from autojudge.checker_staging import REFERENCE_OUTPUT_NAME, TESTCASE_INPUT_NAME, build_checker_data_archive
from autojudge.db import open_db
from autojudge.types import QueuedArenaSubmission
from shared.enumerations import ProblemValidatorType, Verdict
from shared.services.testcase_pending_ops import (
    PendingTestCaseOps,
    reference_change_content,
    sample_output_change_content,
)

pytestmark = pytest.mark.asyncio

CASES: CaseSet = {1: (b"1 2\n", b"old\n"), 2: (b"3 4\n", None)}


async def _checker_problem(session: AsyncSession) -> tuple[str, dict[int, str]]:
    user = _make_arena_user(session)
    await session.flush()
    problem = ArenaProblem(
        arena_number=13,
        title="Reference change",
        owner_id=user.id,
        problem_statement="<p>x</p>",
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    session.add(problem)
    await session.flush()
    rows = [
        ArenaTestCase(
            problem_id=problem.id,
            ordinal=ordinal,
            input_size_bytes=len(data),
            reference_size_bytes=None if reference is None else len(reference),
        )
        for ordinal, (data, reference) in CASES.items()
    ]
    session.add_all(rows)
    await session.commit()
    write_case_files(domain_case_root("arena") / problem.id, CASES, checker=True)
    return problem.id, {row.ordinal: row.id for row in rows}


async def _change_reference(engine: AsyncEngine, problem_id: str, tc_id: str, reference: bytes | None) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        problem = await session.get(ArenaProblem, problem_id)
        assert problem is not None
        await apply_case_action(
            session,
            problem,
            PendingTestCaseOps(replacements={tc_id: reference_change_content(reference)}),
            testcase_dir=domain_case_root("arena"),
        )


def _staged(archive: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        return {
            member.name: tar.extractfile(member).read()  # type: ignore[union-attr]
            for member in tar.getmembers()
            if member.isfile()
        }


async def test_a_rejudged_job_stages_the_new_reference_then_none_after_removal(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    problem_id, ids = await _checker_problem(session)

    await _change_reference(engine, problem_id, ids[2], b"new\r\n")
    async with open_db(engine) as db:
        replaced = await db.load_test_case_snapshot("arena", problem_id)

    await _change_reference(engine, problem_id, ids[1], None)
    async with open_db(engine) as db:
        removed = await db.load_test_case_snapshot("arena", problem_id)

    by_ordinal = {case.ordinal: case for case in replaced.cases}
    assert (by_ordinal[2].input_data, by_ordinal[2].reference_output) == (b"3 4\n", b"new\n")
    assert by_ordinal[1].reference_output == b"old\n"
    files = _staged(build_checker_data_archive(by_ordinal[2], b"out\n"))
    assert files[f"data/{REFERENCE_OUTPUT_NAME}"] == b"new\n"
    assert files[f"data/{TESTCASE_INPUT_NAME}"] == b"3 4\n"

    by_ordinal = {case.ordinal: case for case in removed.cases}
    assert (by_ordinal[1].input_data, by_ordinal[1].reference_output) == (b"1 2\n", None)
    assert f"data/{REFERENCE_OUTPUT_NAME}" not in _staged(build_checker_data_archive(by_ordinal[1], b"out\n"))
    assert removed.artifact_generation == replaced.artifact_generation + 1


async def test_a_redispatched_arena_job_hands_the_checker_the_current_references(
    engine: AsyncEngine, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real Arena job loop, over the real post-change snapshot, stages what was published.

    The contestant run and the checker container are scripted (as in the
    output-checker job tests); the snapshot read is the judge's real one, and
    each case the job hands the checker is turned into the ``/data`` archive by
    the same function the checker runner calls.
    """
    problem_id, ids = await _checker_problem(session)
    await _change_reference(engine, problem_id, ids[2], b"new\n")
    await _change_reference(engine, problem_id, ids[1], None)

    scripted = _Scripted(monkeypatch, arena_submission_job, [_run(Verdict.AC), _run(Verdict.AC)], [])
    handed: list[bytes] = []

    async def _attempt(**kwargs: Any) -> CheckerAttemptResult:
        handed.append(build_checker_data_archive(kwargs["case"], kwargs["contestant_output"]))
        return AC

    monkeypatch.setattr(checker_case, "run_checker_attempt", _attempt)
    async with open_db(engine) as db:
        # The job's own (domain, problem) arguments reach the judge's real snapshot read.
        scripted.db.load_test_case_snapshot = AsyncMock(side_effect=db.load_test_case_snapshot)
        await arena_submission_job.process_arena_submission_job(
            submission=QueuedArenaSubmission(
                judgment_id="judgment-1",
                submission_id="submission-1",
                user_id="user-1",
                problem_id=problem_id,
                problem_number=13,
                problem_title="Reference change",
                language_id="python3",
                source_code="print(1)",
                limits=_LIMITS,
            ),
            db=scripted.db,
            valkey=_valkey(),
            pool_manager=scripted.pool,
            language_registry=_REGISTRY,
            docker_client=scripted.docker,
            executor=_EXECUTOR,
            worker_id="worker-1",
            attempt_token="worker-1:attempt",
        )

    scripted.db.load_test_case_snapshot.assert_awaited_with("arena", problem_id)
    staged = [_staged(archive) for archive in handed]
    assert [files[f"data/{TESTCASE_INPUT_NAME}"] for files in staged] == [b"1 2\n", b"3 4\n"]
    assert [files.get(f"data/{REFERENCE_OUTPUT_NAME}") for files in staged] == [None, b"new\n"]


async def test_output_only_edit_preserves_files_staged_for_the_checker(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    """Publishing a sample output never changes its judging inputs."""
    problem_id, ids = await _checker_problem(session)
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    root = domain_case_root("arena")
    async with open_db(engine) as db:
        before = await db.load_test_case_snapshot("arena", problem_id)
        await apply_case_action(
            session,
            problem,
            PendingTestCaseOps(replacements={ids[1]: sample_output_change_content(b"public result", make_sample=True)}),
            testcase_dir=root,
        )
        after = await db.load_test_case_snapshot("arena", problem_id)

    assert (root / problem_id / "001.out").read_bytes() == b"public result"
    assert before.cases == after.cases
    contestant_output = b"accepted result"
    before_files = _staged(build_checker_data_archive(before.cases[0], contestant_output))
    after_files = _staged(build_checker_data_archive(after.cases[0], contestant_output))
    assert before_files == after_files
    assert set(after_files.values()) == {b"1 2\n", b"old\n", contestant_output}
