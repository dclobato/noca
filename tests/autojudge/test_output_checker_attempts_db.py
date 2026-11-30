#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker attempt rows and internal-failure case results in the database (#8)."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest
from _autojudge_db_seeds import TEST_ATTEMPT_TOKEN, _make_language
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from test_autojudge_db_arena_results import _seed_judgment as _seed_arena_judgment

from autojudge.checker_case import CheckerAttemptRecord
from autojudge.checker_runner import CHECKER_STDOUT_CAP_BYTES, CheckerAttemptResult
from autojudge.checker_verdict import STAGING_FAILURE, CheckerClassification, CheckerOutcomeKind
from autojudge.db import open_db
from autojudge.types import JudgmentOwnershipLost
from shared.db_schema import (
    arena_submission_output_checker_attempts,
    profiling_case_results,
    profiling_output_checker_attempts,
    solution_test_case_results,
    solution_test_output_checker_attempts,
    solution_test_runs,
    submission_judgments,
    submission_output_checker_attempts,
    submission_test_results,
)
from shared.enumerations import JudgmentStatus, OutputCheckerFailureReason, ProfilingStatus, Verdict
from web.models.problem import ProfilingRun

pytestmark = pytest.mark.asyncio


def _record(ordinal: int, number: int, result: CheckerAttemptResult) -> CheckerAttemptRecord:
    return CheckerAttemptRecord(test_case_ordinal=ordinal, attempt_number=number, result=result)


def _clean(verdict: Verdict, **fields: Any) -> CheckerAttemptResult:
    values: dict[str, Any] = {"exit_code": {Verdict.AC: 0, Verdict.WA: 1, Verdict.PE: 2}[verdict], "stdout_bytes": 0}
    values.update(fields)
    return CheckerAttemptResult(CheckerClassification(CheckerOutcomeKind.VERDICT, verdict=verdict), **values)


_CRASH = CheckerAttemptResult(
    CheckerClassification(CheckerOutcomeKind.CRASH, failure_reason=OutputCheckerFailureReason.SIGNAL),
    exit_signal=11,
    wall_time_ms=3,
    stderr_excerpt=b"Segmentation fault",
)


_CLAIMED: dict[str, bool] = {}


async def _rows(engine: AsyncEngine, table: Any, owner_column: str, owner_id: str) -> list[Any]:
    async with engine.connect() as connection:
        result = await connection.execute(
            select(table).where(table.c[owner_column] == owner_id).order_by(table.c.attempt_number)
        )
        return list(result.mappings())


async def _write(engine: AsyncEngine, judgment_id: str, *records: CheckerAttemptRecord) -> None:
    async with open_db(engine) as db:
        if not _CLAIMED.get(judgment_id):
            await db.set_judgment_dispatched(judgment_id, "worker-1", TEST_ATTEMPT_TOKEN)
            _CLAIMED[judgment_id] = True
        for record in records:
            await db.record_output_checker_attempt(
                record, target="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN
            )


async def test_attempt_1_of_a_new_case_clears_the_previous_case(engine: AsyncEngine, seed_data: dict) -> None:
    judgment_id = seed_data["judgment"].id

    await _write(engine, judgment_id, _record(1, 1, _CRASH), _record(1, 2, _clean(Verdict.AC)))
    await _write(engine, judgment_id, _record(2, 1, _clean(Verdict.WA, stdout_excerpt=b"Wrong Answer\n")))

    rows = await _rows(engine, submission_output_checker_attempts, "judgment_id", judgment_id)
    assert [(row["test_case_ordinal"], row["attempt_number"], row["checker_verdict"]) for row in rows] == [(2, 1, "WA")]
    assert rows[0]["stdout_excerpt"] == "Wrong Answer\n"
    assert rows[0]["failure_reason"] is None


async def test_both_rows_survive_while_the_retried_case_is_the_last(engine: AsyncEngine, seed_data: dict) -> None:
    judgment_id = seed_data["judgment"].id

    await _write(engine, judgment_id, _record(3, 1, _CRASH), _record(3, 2, _clean(Verdict.AC)))

    rows = await _rows(engine, submission_output_checker_attempts, "judgment_id", judgment_id)
    assert [(row["attempt_number"], row["checker_verdict"], row["failure_reason"]) for row in rows] == [
        (1, None, "signal"),
        (2, "AC", None),
    ]
    assert rows[0]["exit_signal"] == 11
    assert rows[0]["stderr_excerpt"] == "Segmentation fault"


async def test_a_recovered_duplicate_attempt_2_replaces_itself(engine: AsyncEngine, seed_data: dict) -> None:
    judgment_id = seed_data["judgment"].id

    await _write(engine, judgment_id, _record(1, 1, _CRASH), _record(1, 2, _CRASH), _record(1, 2, _clean(Verdict.PE)))

    rows = await _rows(engine, submission_output_checker_attempts, "judgment_id", judgment_id)
    assert [(row["attempt_number"], row["checker_verdict"]) for row in rows] == [(1, None), (2, "PE")]


async def test_a_staging_failure_has_no_process_fields(engine: AsyncEngine, seed_data: dict) -> None:
    judgment_id = seed_data["judgment"].id

    await _write(engine, judgment_id, _record(1, 1, CheckerAttemptResult(STAGING_FAILURE)))

    (row,) = await _rows(engine, submission_output_checker_attempts, "judgment_id", judgment_id)
    assert row["failure_reason"] == OutputCheckerFailureReason.STAGING.value
    assert [row[column] for column in ("exit_code", "exit_signal", "wall_time_ms", "memory_kb", "stdout_bytes")] == [
        None
    ] * 5


async def test_excerpts_keep_the_flag_and_count_and_are_safe_text(engine: AsyncEngine, seed_data: dict) -> None:
    judgment_id = seed_data["judgment"].id
    kept = b"\xff\xfeok\x00done" + b"x" * (CHECKER_STDOUT_CAP_BYTES - 10)

    await _write(
        engine,
        judgment_id,
        _record(
            1,
            1,
            _clean(
                Verdict.WA,
                stdout_excerpt=kept,
                stdout_truncated=True,
                stdout_bytes=CHECKER_STDOUT_CAP_BYTES + 5,
                stderr_excerpt=b"bad \xc3\x28 byte\x00",
            ),
        ),
    )

    (row,) = await _rows(engine, submission_output_checker_attempts, "judgment_id", judgment_id)
    assert row["stdout_truncated"] is True
    assert row["stdout_bytes"] == CHECKER_STDOUT_CAP_BYTES + 5
    assert row["stdout_excerpt"].startswith("��okdone")
    assert "\x00" not in row["stdout_excerpt"]
    assert row["stderr_excerpt"] == "bad �( byte"


async def test_a_lost_claim_writes_and_deletes_nothing(engine: AsyncEngine, seed_data: dict) -> None:
    judgment_id = seed_data["judgment"].id
    await _write(engine, judgment_id, _record(1, 1, _CRASH))
    async with engine.begin() as connection:
        await connection.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment_id)
            .values(attempt_token="someone-else")
        )

    with pytest.raises(JudgmentOwnershipLost):
        await _write(engine, judgment_id, _record(2, 1, _clean(Verdict.AC)))

    rows = await _rows(engine, submission_output_checker_attempts, "judgment_id", judgment_id)
    assert [(row["test_case_ordinal"], row["failure_reason"]) for row in rows] == [(1, "signal")]


async def test_an_arena_judgment_keeps_its_last_case_only(engine: AsyncEngine, session: AsyncSession) -> None:
    judgment, _ = await _seed_arena_judgment(session)

    async with open_db(engine) as db:
        for record in (_record(1, 1, _clean(Verdict.AC)), _record(2, 1, _CRASH), _record(2, 2, _CRASH)):
            await db.record_output_checker_attempt(
                record, target="arena", owner_id=judgment.id, attempt_token=TEST_ATTEMPT_TOKEN
            )

    rows = await _rows(engine, arena_submission_output_checker_attempts, "judgment_id", judgment.id)
    assert [(row["test_case_ordinal"], row["attempt_number"]) for row in rows] == [(2, 1), (2, 2)]


async def _solution_test_run(session: AsyncSession, problem_id: str) -> str:
    # ``seed_data`` already created the python3 language.
    run_id = str(uuid.uuid4())
    await session.execute(
        solution_test_runs.insert().values(
            id=run_id,
            problem_id=problem_id,
            language_id="python3",
            source_code="print('x')",
            source_hash="0" * 64,
            source_size_bytes=10,
            status=JudgmentStatus.JUDGING,
            attempt_token=TEST_ATTEMPT_TOKEN,
            triggered_by_label="judge-1",
        )
    )
    await session.commit()
    return run_id


async def test_solution_tests_store_attempts_and_internal_failure_rows(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict
) -> None:
    run_id = await _solution_test_run(session, seed_data["problem"].id)
    case = seed_data["test_cases"][0]

    async with open_db(engine) as db:
        await db.record_output_checker_attempt(
            _record(1, 1, _CRASH), target="solution_test", owner_id=run_id, attempt_token=TEST_ATTEMPT_TOKEN
        )
        await db.insert_solution_test_case_result(
            solution_test_run_id=run_id,
            test_case_id=case.id,
            ordinal=1,
            verdict=None,
            internal_failure=True,
            stdout_excerpt=b"42\n",
            attempt_token=TEST_ATTEMPT_TOKEN,
        )

    assert len(await _rows(engine, solution_test_output_checker_attempts, "solution_test_run_id", run_id)) == 1
    async with engine.connect() as connection:
        row = (
            (
                await connection.execute(
                    select(solution_test_case_results).where(
                        solution_test_case_results.c.solution_test_run_id == run_id
                    )
                )
            )
            .mappings()
            .one()
        )
    assert (row["verdict"], row["internal_failure"], row["stdout_excerpt"]) == (None, True, "42\n")


async def test_profiling_stores_attempts_excerpts_and_internal_failure_rows(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict
) -> None:
    language = _make_language(session, "cpp-profiling")
    run = ProfilingRun(
        problem_id=seed_data["problem"].id,
        language_id=language.id,
        source_code="int main() {}",
        source_hash=hashlib.sha256(b"int main() {}").hexdigest(),
        status=ProfilingStatus.RUNNING,
        safety_factor=1.5,
        attempt_token=TEST_ATTEMPT_TOKEN,
    )
    session.add(run)
    await session.commit()

    async with open_db(engine) as db:
        await db.record_output_checker_attempt(
            _record(1, 1, _clean(Verdict.AC)), target="profiling", owner_id=run.id, attempt_token=TEST_ATTEMPT_TOKEN
        )
        await db.insert_profiling_case_result(
            profiling_run_id=run.id,
            test_case_id=seed_data["test_cases"][0].id,
            ordinal=1,
            verdict=None,
            total_wall_time_ms=10,
            peak_memory_kb=100,
            peak_output_bytes=3,
            peak_pids=1,
            exit_code=0,
            attempt_token=TEST_ATTEMPT_TOKEN,
            stdout_excerpt=b"out",
            stderr_excerpt=b"err",
            internal_failure=True,
        )

    assert len(await _rows(engine, profiling_output_checker_attempts, "profiling_run_id", run.id)) == 1
    async with engine.connect() as connection:
        row = (
            (
                await connection.execute(
                    select(profiling_case_results).where(profiling_case_results.c.profiling_run_id == run.id)
                )
            )
            .mappings()
            .one()
        )
    assert (row["verdict"], row["internal_failure"], row["stdout_excerpt"], row["stderr_excerpt"]) == (
        None,
        True,
        "out",
        "err",
    )


async def test_a_contest_internal_failure_row_keeps_the_contestant_excerpts(
    engine: AsyncEngine, seed_data: dict
) -> None:
    judgment_id = seed_data["judgment"].id

    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-1", TEST_ATTEMPT_TOKEN)
        await db.insert_test_result(
            judgment_id=judgment_id,
            test_case_id=seed_data["test_cases"][0].id,
            verdict=None,
            wall_time_ms=12,
            memory_kb=2048,
            exit_code=0,
            exit_signal=None,
            stdout_excerpt=b"7\n",
            stderr_excerpt=b"debug",
            attempt_token=TEST_ATTEMPT_TOKEN,
            internal_failure=True,
        )

    async with engine.connect() as connection:
        row = (
            (
                await connection.execute(
                    select(submission_test_results).where(submission_test_results.c.judgment_id == judgment_id)
                )
            )
            .mappings()
            .one()
        )
    assert (row["verdict"], row["internal_failure"], row["wall_time_ms"], row["stdout_excerpt"]) == (
        None,
        True,
        12,
        "7\n",
    )
