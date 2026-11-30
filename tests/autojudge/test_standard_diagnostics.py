#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Diagnostics history of standard-judge Contest judgments, end to end (#347).

The real Contest pipeline runs through the ``process_job`` seam against the
SQLite test database; compilation and execution are faked, so no Docker is
needed. Each test reads back ``judge_dispatches`` and ``judge_case_attempts``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from _autojudge_worker_fakes import _FakeValkey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from autojudge.db import QueuedSubmission, open_db
from autojudge.runner import CompileResult, RunResult
from autojudge.types import IsolateError
from shared.db_schema import judge_case_attempts, judge_dispatches, submission_test_results
from shared.enumerations import JudgmentStatus, Verdict
from shared.language_registry import default_language_registry
from web.models.submission import SubmissionJudgment

RECOVERABLE = "suspicious sandbox signal kill"


def _queued(seed: dict[str, Any]) -> QueuedSubmission:
    sub = seed["submission"]
    return QueuedSubmission(
        judgment_id=seed["judgment"].id,
        submission_id=sub.id,
        contest_id=seed["contest"].id,
        contest_start_time=seed["contest"].start_time,
        problem_id=seed["problem"].id,
        team_id=sub.team_id,
        language_id=sub.language_id,
        source_code=sub.source_code,
        autojudge_only=True,
        accept_pe=False,
        stop_updating_scoreboard=120,
    )


def _write_cases(tmp_path: Path, problem_id: str, count: int) -> None:
    prob_dir = tmp_path / "contest" / problem_id
    prob_dir.mkdir(parents=True)
    for ordinal in range(1, count + 1):
        (prob_dir / f"{ordinal:03d}.in").write_bytes(f"{ordinal}\n".encode())
        (prob_dir / f"{ordinal:03d}.out").write_bytes(f"{ordinal}\n".encode())


def _run_result(verdict: Verdict) -> RunResult:
    return RunResult(
        verdict=verdict, exit_code=0, wall_time_ms=10, memory_kb=128, stdout_excerpt=b"ok", stderr_excerpt=b""
    )


async def _judge(
    engine: AsyncEngine,
    session: AsyncSession,
    seed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    runs: list[Any],
    compile_ok: bool = True,
    cases: int = 2,
    pool: AsyncMock | None = None,
) -> AsyncMock:
    """Judge the seeded submission with ``runs`` as successive run outcomes."""
    _write_cases(tmp_path, seed["problem"].id, cases)
    monkeypatch.setattr("autojudge.submission_job.settings.PROBLEM_TESTCASE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "autojudge.submission_job.compile_submission",
        AsyncMock(
            return_value=CompileResult(success=True, exit_code=0, compile_log="", artifact_data=b"artifact")
            if compile_ok
            else CompileResult(success=False, exit_code=1, compile_log="syntax error")
        ),
    )
    monkeypatch.setattr("autojudge.repetitions.run_test_case", AsyncMock(side_effect=runs))
    if pool is None:
        pool = AsyncMock()
        pool.acquire = AsyncMock(side_effect=["container-1", "container-2", "container-3"])
        pool.release = AsyncMock()

    from autojudge.worker import _dispatch_job
    from shared.queue_schema import JobKind

    await session.close()
    async with open_db(engine) as db:
        await _dispatch_job(
            job_id=seed["judgment"].id,
            job_kind=JobKind.SUBMISSION,
            db=db,
            valkey=_FakeValkey(),
            pool_manager=pool,
            language_registry=default_language_registry(),
            docker_client=AsyncMock(),
            executor=None,
            wid="worker-1",
        )
    return pool


async def _history(engine: AsyncEngine, judgment_id: str) -> tuple[list[Any], list[Any]]:
    async with async_sessionmaker(engine)() as reader:
        dispatches = (
            (
                await reader.execute(
                    select(judge_dispatches).where(judge_dispatches.c.submission_judgment_id == judgment_id)
                )
            )
            .mappings()
            .all()
        )
        ids = [row["id"] for row in dispatches]
        cases = (
            (
                await reader.execute(
                    select(judge_case_attempts)
                    .where(judge_case_attempts.c.dispatch_id.in_(ids))
                    .order_by(judge_case_attempts.c.test_case_ordinal, judge_case_attempts.c.attempt_number)
                )
            )
            .mappings()
            .all()
        )
    return list(dispatches), list(cases)


async def _status(engine: AsyncEngine, judgment_id: str) -> JudgmentStatus:
    async with async_sessionmaker(engine)() as reader:
        judgment = await reader.get(SubmissionJudgment, judgment_id)
        assert judgment is not None
        return judgment.status


async def test_an_accepted_standard_judgment_records_every_case_without_interactive_measures(
    engine, session: AsyncSession, seed_data, monkeypatch, tmp_path
) -> None:
    judgment_id = seed_data["judgment"].id
    await _judge(engine, session, seed_data, monkeypatch, tmp_path, runs=[_run_result(Verdict.AC)] * 2)

    [dispatch], cases = await _history(engine, judgment_id)
    assert dispatch["judge_mode"] == "standard"
    assert (dispatch["state"], dispatch["end_reason"]) == ("completed", "verdict")
    assert dispatch["cases_started_at"] is not None and dispatch["finished_at"] is not None
    assert [(case["test_case_ordinal"], case["attempt_number"]) for case in cases] == [(1, 1), (2, 1)]
    for case in cases:
        assert case["verdict"] == Verdict.AC
        assert case["repetitions_run"] == 1
        assert case["wall_time_ms"] == 10 and case["memory_kb"] == 128
        assert case["failure_reason"] is None and case["crash_reason"] is None
        # Interactive-only measures stay NULL, never zero.
        for column in ("acquire_ms", "setup_ms", "conversation_ms", "finalize_ms"):
            assert case[column] is None
        for column in ("user_lines", "validator_lines", "user_bytes", "validator_bytes"):
            assert case[column] is None
    async with async_sessionmaker(engine)() as reader:
        result_walls = (
            await reader.execute(
                select(submission_test_results.c.wall_time_ms).where(
                    submission_test_results.c.judgment_id == judgment_id
                )
            )
        ).scalars()
        assert sorted(result_walls) == [case["wall_time_ms"] for case in cases]


async def test_a_wrong_answer_stops_the_history_at_the_failing_case(
    engine, session: AsyncSession, seed_data, monkeypatch, tmp_path
) -> None:
    judgment_id = seed_data["judgment"].id
    await _judge(
        engine, session, seed_data, monkeypatch, tmp_path, runs=[_run_result(Verdict.WA), _run_result(Verdict.AC)]
    )

    [dispatch], cases = await _history(engine, judgment_id)
    assert (dispatch["state"], dispatch["end_reason"]) == ("completed", "verdict")
    assert [(case["test_case_ordinal"], case["verdict"]) for case in cases] == [(1, Verdict.WA)]


async def test_a_compile_error_records_a_dispatch_that_never_reached_its_cases(
    engine, session: AsyncSession, seed_data, monkeypatch, tmp_path
) -> None:
    judgment_id = seed_data["judgment"].id
    await _judge(engine, session, seed_data, monkeypatch, tmp_path, runs=[], compile_ok=False)

    [dispatch], cases = await _history(engine, judgment_id)
    assert (dispatch["state"], dispatch["end_reason"]) == ("completed", "verdict")
    assert dispatch["cases_started_at"] is None
    assert cases == []


async def test_an_asset_mismatch_closes_the_dispatch_in_error_and_keeps_the_judgment_retryable(
    engine, session: AsyncSession, seed_data, monkeypatch, tmp_path
) -> None:
    """Two test-case rows but one file pair on disk: an asset problem, retried instead of FAILED."""
    judgment_id = seed_data["judgment"].id
    await _judge(engine, session, seed_data, monkeypatch, tmp_path, runs=[], cases=1)

    # The snapshot is read right after the claim, before compilation.
    assert await _status(engine, judgment_id) == JudgmentStatus.DISPATCHED
    [dispatch], cases = await _history(engine, judgment_id)
    assert (dispatch["state"], dispatch["end_reason"]) == ("interrupted", "error")
    assert dispatch["finished_at"] is not None
    assert cases == []


async def test_a_recoverable_sandbox_failure_keeps_both_attempts_and_swaps_the_container(
    engine, session: AsyncSession, seed_data, monkeypatch, tmp_path
) -> None:
    judgment_id = seed_data["judgment"].id
    pool = await _judge(
        engine,
        session,
        seed_data,
        monkeypatch,
        tmp_path,
        runs=[IsolateError(RECOVERABLE), _run_result(Verdict.AC), _run_result(Verdict.AC)],
    )

    [dispatch], cases = await _history(engine, judgment_id)
    assert (dispatch["state"], dispatch["end_reason"]) == ("completed", "verdict")
    assert [
        (case["test_case_ordinal"], case["attempt_number"], case["verdict"], case["failure_reason"]) for case in cases
    ] == [(1, 1, None, "isolate_runtime"), (1, 2, Verdict.AC, None), (2, 1, Verdict.AC, None)]
    assert cases[0]["repetitions_run"] is None
    # The failed container is released once; the replacement serves case 2 and is released at the end.
    assert [call.args[0] for call in pool.release.await_args_list] == ["container-1", "container-2"]


async def test_an_unrecoverable_failure_records_the_attempt_and_ends_the_dispatch_in_error(
    engine, session: AsyncSession, seed_data, monkeypatch, tmp_path
) -> None:
    judgment_id = seed_data["judgment"].id
    await _judge(
        engine, session, seed_data, monkeypatch, tmp_path, runs=[_run_result(Verdict.AC), IsolateError("boom")]
    )

    [dispatch], cases = await _history(engine, judgment_id)
    assert (dispatch["state"], dispatch["end_reason"]) == ("interrupted", "error")
    assert [(case["test_case_ordinal"], case["verdict"], case["failure_reason"]) for case in cases] == [
        (1, Verdict.AC, None),
        (2, None, "internal_error"),
    ]


async def test_a_failed_retry_records_both_failures(
    engine, session: AsyncSession, seed_data, monkeypatch, tmp_path
) -> None:
    judgment_id = seed_data["judgment"].id
    await _judge(
        engine,
        session,
        seed_data,
        monkeypatch,
        tmp_path,
        runs=[IsolateError(RECOVERABLE), IsolateError(RECOVERABLE)],
    )

    [dispatch], cases = await _history(engine, judgment_id)
    assert dispatch["end_reason"] == "error"
    assert [(case["attempt_number"], case["failure_reason"]) for case in cases] == [
        (1, "isolate_runtime"),
        (2, "internal_error"),
    ]


async def test_a_failed_reacquisition_keeps_only_the_first_attempt(
    engine, session: AsyncSession, seed_data, monkeypatch, tmp_path
) -> None:
    from autojudge.pool import PoolExhaustedError

    judgment_id = seed_data["judgment"].id
    pool = AsyncMock()
    pool.acquire = AsyncMock(side_effect=["container-1", PoolExhaustedError("no container")])
    pool.release = AsyncMock()
    await _judge(engine, session, seed_data, monkeypatch, tmp_path, runs=[IsolateError(RECOVERABLE)], pool=pool)

    assert await _status(engine, judgment_id) == JudgmentStatus.JUDGING
    [dispatch], cases = await _history(engine, judgment_id)
    assert dispatch["end_reason"] == "error"
    assert [(case["attempt_number"], case["failure_reason"]) for case in cases] == [(1, "isolate_runtime")]
    assert [call.args[0] for call in pool.release.await_args_list] == ["container-1"]
