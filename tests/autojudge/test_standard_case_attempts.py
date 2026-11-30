#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Unit tests of the shared standard-judge case step (#347, #349).

Covers the real repetition count, the single sandbox retry and its container
swap, exception precedence when recording a failed attempt, cancellation, and
the queue-ownership renewal before every attempt.
"""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Any
from unittest.mock import AsyncMock

import pytest

import autojudge.repetitions as repetitions_module
import autojudge.submission_job as submission_job
from autojudge.pool import PoolExhaustedError
from autojudge.runner import RunResult
from autojudge.standard_case_attempts import CaseContainer, StandardCaseAttempt, run_standard_case
from autojudge.types import IsolateError, JudgmentOwnershipLost, ProblemLimits, RepetitionCaseResult
from shared.enumerations import CaseFailureReason, Verdict
from shared.language_registry import default_language_registry

RECOVERABLE = "suspicious sandbox signal kill"


def _repetitions(verdict: Verdict = Verdict.AC, runs: int = 1) -> RepetitionCaseResult:
    return RepetitionCaseResult(
        verdict=verdict,
        total_wall_time_ms=10 * runs,
        peak_memory_kb=64,
        peak_output_bytes=3,
        peak_pids=1,
        exit_code=0,
        exit_signal=None,
        stdout_excerpt=b"",
        stderr_excerpt=b"",
        runs=runs,
    )


class _Pool:
    """Pool double that records acquisitions and releases in order."""

    def __init__(self, acquired: list[Any]) -> None:
        self._acquired = list(acquired)
        self.events: list[str] = []

    async def acquire(self, language_id: str) -> str:
        outcome = self._acquired.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        self.events.append(f"acquire {outcome}")
        return outcome

    async def release(self, container_id: str) -> None:
        self.events.append(f"release {container_id}")


async def _step(
    runner: AsyncMock,
    *,
    container: CaseContainer,
    record: AsyncMock | None = None,
    progress: AsyncMock | None = None,
    dispatch_id: str | None = "dispatch-1",
) -> Any:
    return await run_standard_case(
        ordinal=3,
        container=container,
        run_repetitions=runner,
        dispatch_id=dispatch_id,
        record_attempt=record,
        on_progress=progress,
        log_label="judging submission",
        log_context={"judgment_id": "j"},
    )


# ---------------------------------------------------------------------------
# Repetition count (F1)
# ---------------------------------------------------------------------------


def _run(verdict: Verdict, wall_time_ms: int = 10) -> RunResult:
    return RunResult(
        verdict=verdict, exit_code=0, wall_time_ms=wall_time_ms, memory_kb=8, stdout_excerpt=b"", stderr_excerpt=b""
    )


async def _repeat(monkeypatch: pytest.MonkeyPatch, runs: list[RunResult], *, repetitions: int, limit_ms: int) -> Any:
    monkeypatch.setattr(repetitions_module, "run_test_case", AsyncMock(side_effect=runs))
    return await submission_job._run_repeated_test_case(
        container_id="c",
        language=default_language_registry()["python3"],
        limits=ProblemLimits(limit_ms, 65536, 16, 1024, repetitions=repetitions),
        artifact_data=b"a",
        input_data=b"i",
        expected_output=b"o",
        docker_client=AsyncMock(),
        executor=AsyncMock(),
    )


async def test_every_accepted_repetition_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _repeat(monkeypatch, [_run(Verdict.AC)] * 3, repetitions=3, limit_ms=1000)
    assert (result.verdict, result.runs) == (Verdict.AC, 3)


async def test_a_failing_run_stops_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _repeat(monkeypatch, [_run(Verdict.AC), _run(Verdict.WA)], repetitions=3, limit_ms=1000)
    assert (result.verdict, result.runs) == (Verdict.WA, 2)


async def test_an_exhausted_budget_counts_only_the_runs_performed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two runs use the whole 3 x 100 ms budget, so the third never starts."""
    result = await _repeat(monkeypatch, [_run(Verdict.AC, 150), _run(Verdict.AC, 150)], repetitions=3, limit_ms=100)
    assert (result.verdict, result.runs) == (Verdict.TLE, 2)


async def test_each_attempt_reports_its_own_count(monkeypatch: pytest.MonkeyPatch) -> None:
    first = await _repeat(monkeypatch, [_run(Verdict.AC), _run(Verdict.AC)], repetitions=2, limit_ms=1000)
    second = await _repeat(monkeypatch, [_run(Verdict.WA)], repetitions=2, limit_ms=1000)
    assert (first.runs, second.runs) == (2, 1)


# ---------------------------------------------------------------------------
# Progress renewal (#349)
# ---------------------------------------------------------------------------


async def test_ownership_is_renewed_before_every_attempt() -> None:
    events: list[str] = []
    progress = AsyncMock(side_effect=lambda: events.append("renew"))

    async def runner(*, container_id: str) -> RepetitionCaseResult:
        events.append(f"run {container_id}")
        if len(events) == 2:
            raise IsolateError(RECOVERABLE)
        return _repetitions()

    pool = _Pool(["c2"])
    await _step(
        runner,  # type: ignore[arg-type]
        container=CaseContainer(pool, "python3", "c1"),  # type: ignore[arg-type]
        record=AsyncMock(),
        progress=progress,
    )

    assert events == ["renew", "run c1", "renew", "run c2"]


async def test_a_refused_renewal_stops_before_running() -> None:
    runner = AsyncMock(return_value=_repetitions())
    progress = AsyncMock(side_effect=JudgmentOwnershipLost("lost"))
    with pytest.raises(JudgmentOwnershipLost):
        await _step(runner, container=CaseContainer(_Pool([]), "python3", "c1"), progress=progress)  # type: ignore[arg-type]
    runner.assert_not_awaited()


# ---------------------------------------------------------------------------
# Successful attempts
# ---------------------------------------------------------------------------


async def test_a_successful_attempt_is_returned_for_the_result_row_not_written_alone() -> None:
    record = AsyncMock()
    outcome = await _step(
        AsyncMock(return_value=_repetitions(runs=2)),
        container=CaseContainer(_Pool([]), "python3", "c1"),  # type: ignore[arg-type]
        record=record,
    )

    record.assert_not_awaited()
    attempt = outcome.attempt
    assert isinstance(attempt, StandardCaseAttempt)
    assert (attempt.dispatch_id, attempt.ordinal, attempt.attempt_number) == ("dispatch-1", 3, 1)
    assert attempt.result is outcome.result and attempt.failure_reason is None
    assert attempt.duration_ms >= 0 and attempt.finished_at >= attempt.started_at


async def test_no_dispatch_means_no_history() -> None:
    record = AsyncMock()
    with pytest.raises(IsolateError):
        await _step(
            AsyncMock(side_effect=IsolateError("boom")),
            container=CaseContainer(_Pool([]), "python3", "c1"),  # type: ignore[arg-type]
            record=record,
            dispatch_id=None,
        )
    record.assert_not_awaited()


# ---------------------------------------------------------------------------
# Exceptional exits and their precedence (F2)
# ---------------------------------------------------------------------------


async def test_the_failed_attempt_is_recorded_before_its_container_is_released() -> None:
    pool = _Pool(["c2"])
    record = AsyncMock(side_effect=lambda attempt: pool.events.append(f"record attempt {attempt.attempt_number}"))
    container = CaseContainer(pool, "python3", "c1")  # type: ignore[arg-type]
    outcome = await _step(
        AsyncMock(side_effect=[IsolateError(RECOVERABLE), _repetitions()]), container=container, record=record
    )

    assert pool.events == ["record attempt 1", "release c1", "acquire c2"]
    [failed] = [call.args[0] for call in record.await_args_list]
    assert (failed.attempt_number, failed.failure_reason, failed.result) == (1, CaseFailureReason.ISOLATE_RUNTIME, None)
    assert outcome.attempt.attempt_number == 2
    assert container.container_id == "c2"


async def test_an_unrecoverable_failure_is_recorded_and_re_raised_unchanged() -> None:
    error = IsolateError("boom")
    record = AsyncMock()
    with pytest.raises(IsolateError) as raised:
        await _step(
            AsyncMock(side_effect=error),
            container=CaseContainer(_Pool([]), "python3", "c1"),  # type: ignore[arg-type]
            record=record,
        )
    assert raised.value is error
    [attempt] = [call.args[0] for call in record.await_args_list]
    assert attempt.failure_reason == CaseFailureReason.INTERNAL_ERROR


async def test_a_second_recoverable_failure_is_an_internal_error() -> None:
    record = AsyncMock()
    with pytest.raises(IsolateError):
        await _step(
            AsyncMock(side_effect=[IsolateError(RECOVERABLE), IsolateError(RECOVERABLE)]),
            container=CaseContainer(_Pool(["c2"]), "python3", "c1"),  # type: ignore[arg-type]
            record=record,
        )
    assert [(call.args[0].attempt_number, call.args[0].failure_reason) for call in record.await_args_list] == [
        (1, CaseFailureReason.ISOLATE_RUNTIME),
        (2, CaseFailureReason.INTERNAL_ERROR),
    ]


async def test_ownership_loss_while_recording_takes_precedence_over_the_execution_error() -> None:
    error = IsolateError("boom")
    with pytest.raises(JudgmentOwnershipLost) as raised:
        await _step(
            AsyncMock(side_effect=error),
            container=CaseContainer(_Pool([]), "python3", "c1"),  # type: ignore[arg-type]
            record=AsyncMock(side_effect=JudgmentOwnershipLost("taken over")),
        )
    assert raised.value.__cause__ is error


async def test_any_other_recording_error_keeps_the_execution_error(caplog: pytest.LogCaptureFixture) -> None:
    error = IsolateError("boom")
    with pytest.raises(IsolateError) as raised:
        await _step(
            AsyncMock(side_effect=error),
            container=CaseContainer(_Pool([]), "python3", "c1"),  # type: ignore[arg-type]
            record=AsyncMock(side_effect=OSError("database unreachable")),
        )
    assert raised.value is error
    assert "Could not record the diagnostics" in caplog.text


async def test_a_recording_error_on_a_recoverable_failure_still_retries() -> None:
    outcome = await _step(
        AsyncMock(side_effect=[IsolateError(RECOVERABLE), _repetitions()]),
        container=CaseContainer(_Pool(["c2"]), "python3", "c1"),  # type: ignore[arg-type]
        record=AsyncMock(side_effect=OSError("database unreachable")),
    )
    assert outcome.attempt.attempt_number == 2


async def test_ownership_loss_while_recording_a_recoverable_failure_stops_the_retry() -> None:
    runner = AsyncMock(side_effect=[IsolateError(RECOVERABLE), _repetitions()])
    with pytest.raises(JudgmentOwnershipLost):
        await _step(
            runner,
            container=CaseContainer(_Pool(["c2"]), "python3", "c1"),  # type: ignore[arg-type]
            record=AsyncMock(side_effect=JudgmentOwnershipLost("taken over")),
        )
    assert runner.await_count == 1


async def test_cancellation_records_nothing() -> None:
    record = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await _step(
            AsyncMock(side_effect=asyncio.CancelledError()),
            container=CaseContainer(_Pool([]), "python3", "c1"),  # type: ignore[arg-type]
            record=record,
        )
    record.assert_not_awaited()


# ---------------------------------------------------------------------------
# Container lifecycle (F6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", [PoolExhaustedError("none left"), asyncio.CancelledError()])
async def test_a_failed_reacquisition_leaves_nothing_to_release_twice(failure: BaseException) -> None:
    pool = _Pool([failure])
    container = CaseContainer(pool, "python3", "c1")  # type: ignore[arg-type]
    with pytest.raises(type(failure)):
        await _step(AsyncMock(side_effect=IsolateError(RECOVERABLE)), container=container, record=AsyncMock())

    assert container.container_id is None
    assert pool.events == ["release c1"]


async def test_the_runner_receives_the_current_container() -> None:
    runner = AsyncMock(side_effect=[IsolateError(RECOVERABLE), _repetitions()])
    await _step(runner, container=CaseContainer(_Pool(["c2"]), "python3", "c1"), record=AsyncMock())  # type: ignore[arg-type]
    assert [call.kwargs["container_id"] for call in runner.await_args_list] == ["c1", "c2"]


async def test_the_contest_loop_passes_a_keyword_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loops hand over ``partial(_run_repeated_test_case, ...)``; it must accept ``container_id``."""
    monkeypatch.setattr(repetitions_module, "run_test_case", AsyncMock(return_value=_run(Verdict.AC)))
    runner = partial(
        submission_job._run_repeated_test_case,
        language=default_language_registry()["python3"],
        limits=ProblemLimits(1000, 65536, 16, 1024),
        artifact_data=b"a",
        input_data=b"i",
        expected_output=b"o",
        docker_client=AsyncMock(),
        executor=AsyncMock(),
    )
    outcome = await _step(runner, container=CaseContainer(_Pool([]), "python3", "c1"))  # type: ignore[arg-type]
    assert (outcome.result.verdict, outcome.result.runs) == (Verdict.AC, 1)
