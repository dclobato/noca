#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Every entry point judges an output-checker problem through the same path (#381).

The contestant runner and the checker attempt are scripted; the job loops, the
checker judge, its retry rule and the failure handling of each domain are real.
"""

from __future__ import annotations

import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from _snapshot_helpers import make_snapshot, snapshot_db

from autojudge import (
    arena_submission_job,
    checker_case,
    profiling_job,
    profiling_steps,
    solution_test_job,
    submission_job,
)
from autojudge.checker_case import PreparedOutputChecker
from autojudge.checker_runner import CheckerAttemptResult
from autojudge.checker_verdict import COMMUNICATION_FAILURE, CheckerClassification, CheckerOutcomeKind
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.types import (
    CompileResult,
    CustomValidatorDispatchState,
    ProblemLimits,
    QueuedArenaSubmission,
    QueuedProfilingRun,
    QueuedSolutionTestRun,
    QueuedSubmission,
    RepetitionCaseResult,
)
from shared.enumerations import OutputCheckerFailureReason, ProblemValidatorType, Verdict
from shared.language_registry import default_language_registry

_REGISTRY = default_language_registry()
_EXECUTOR = ThreadPoolExecutor(max_workers=2)
_LIMITS = ProblemLimits(time_limit_ms=1000, memory_limit_kb=65536, pids_limit=16, output_limit_in_bytes=65536)
_PREPARED = PreparedOutputChecker(_REGISTRY["python3"], CompileResult(True, 0, "", b"checker"), "print(0)")
_SNAPSHOT = make_snapshot(
    ("tc-1", 1, b"1\n", b"1\n"),
    ("tc-2", 2, b"2\n", None),
    ("tc-3", 3, b"3\n", b""),
    validator_type=ProblemValidatorType.OUTPUT_CHECKER,
)


def _clean(verdict: Verdict) -> CheckerAttemptResult:
    code = {Verdict.AC: 0, Verdict.WA: 1, Verdict.PE: 2}[verdict]
    return CheckerAttemptResult(CheckerClassification(CheckerOutcomeKind.VERDICT, verdict=verdict), exit_code=code)


AC, WA, PE = _clean(Verdict.AC), _clean(Verdict.WA), _clean(Verdict.PE)
CRASH = CheckerAttemptResult(
    CheckerClassification(CheckerOutcomeKind.CRASH, failure_reason=OutputCheckerFailureReason.SIGNAL),
    exit_signal=signal.SIGSEGV,
)
CONTRACT = CheckerAttemptResult(
    CheckerClassification(CheckerOutcomeKind.CONTRACT, failure_reason=OutputCheckerFailureReason.CONTRACT_EXIT),
    exit_code=3,
)
LOCAL = CheckerAttemptResult(COMMUNICATION_FAILURE)


def _run(verdict: Verdict, output: bytes = b"out\n") -> RepetitionCaseResult:
    clean = verdict is Verdict.AC
    return RepetitionCaseResult(
        verdict=verdict,
        total_wall_time_ms=10,
        peak_memory_kb=2048,
        peak_output_bytes=len(output),
        peak_pids=1,
        exit_code=0 if clean else 1,
        exit_signal=None,
        stdout_excerpt=output,
        stderr_excerpt=b"",
        runs=1,
        captured_stdout=output if clean else None,
    )


class _Scripted:
    """Scripts the contestant runs and the checker attempts of one job."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        module: Any,
        runs: list[RepetitionCaseResult],
        attempts: list[CheckerAttemptResult],
    ) -> None:
        self.runs = list(runs)
        self.attempts = list(attempts)
        self.expected_outputs: list[bytes | None] = []
        self.checked_outputs: list[bytes] = []
        self.checked_cases: list[int] = []

        async def run(**kwargs: Any) -> RepetitionCaseResult:
            self.expected_outputs.append(kwargs["expected_output"])
            return self.runs.pop(0)

        async def attempt(**kwargs: Any) -> CheckerAttemptResult:
            self.checked_outputs.append(kwargs["contestant_output"])
            self.checked_cases.append(kwargs["case"].ordinal)
            return self.attempts.pop(0)

        runner_module = profiling_steps if module is profiling_job else module
        monkeypatch.setattr(runner_module, "_run_repeated_test_case", run)
        monkeypatch.setattr(module, "compile_submission", AsyncMock(return_value=CompileResult(True, 0, "", b"bin")))
        monkeypatch.setattr(checker_case, "run_checker_attempt", attempt)
        monkeypatch.setattr(checker_case, "_put_bytes", lambda container, data, path: None)
        prepare = AsyncMock(return_value=_PREPARED)
        monkeypatch.setattr(profiling_steps if module is profiling_job else module, "prepare_custom_validator", prepare)
        self.pool = AsyncMock()
        self.pool.acquire = AsyncMock(side_effect=lambda language_id: f"{language_id}-container")
        self.pool.release = AsyncMock()
        self.db = snapshot_db(_SNAPSHOT)
        self.db.get_problem_limits = AsyncMock(return_value=_LIMITS)
        self.db.get_custom_validator_dispatch_state = AsyncMock(
            return_value=CustomValidatorDispatchState(ProblemValidatorType.OUTPUT_CHECKER, None)
        )
        self.docker = Mock()


async def _contest(scripted: _Scripted) -> None:
    await submission_job.process_submission_job(
        QueuedSubmission(
            judgment_id="judgment-1",
            submission_id="submission-1",
            contest_id="contest-1",
            contest_start_time=datetime.now(UTC),
            problem_id="problem-1",
            team_id="team-1",
            language_id="python3",
            source_code="print(1)",
            autojudge_only=False,
            accept_pe=False,
            stop_updating_scoreboard=0,
        ),
        scripted.db,
        AsyncMock(),
        scripted.pool,
        _REGISTRY,
        scripted.docker,
        _EXECUTOR,
        "worker-1",
        "worker-1:attempt",
    )


def _valkey() -> AsyncMock:
    """A Valkey whose ``pipeline()`` is synchronous, as the real client's is."""
    valkey = AsyncMock()
    pipeline = Mock()
    pipeline.execute = AsyncMock()
    valkey.pipeline = Mock(return_value=pipeline)
    return valkey


async def _arena(scripted: _Scripted) -> None:
    await arena_submission_job.process_arena_submission_job(
        submission=QueuedArenaSubmission(
            judgment_id="judgment-1",
            submission_id="submission-1",
            user_id="user-1",
            problem_id="problem-1",
            problem_number=7,
            problem_title="Rodovia",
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


async def _solution_test(scripted: _Scripted) -> None:
    await solution_test_job.process_solution_test_job(
        QueuedSolutionTestRun("run-1", "contest-1", "problem-1", "python3", "print(1)"),
        scripted.db,
        scripted.pool,
        _REGISTRY,
        scripted.docker,
        _EXECUTOR,
        "worker-1",
        "worker-1:attempt",
    )


async def _profiling(scripted: _Scripted) -> None:
    await profiling_job.process_profiling_job(
        QueuedProfilingRun("profiling-1", "contest-1", "problem-1", "python3", "print(1)", 1.5),
        scripted.db,
        scripted.pool,
        _REGISTRY,
        scripted.docker,
        _EXECUTOR,
        "worker-1",
        "worker-1:attempt",
    )


_JOBS = {
    "contest": (submission_job, _contest),
    "arena": (arena_submission_job, _arena),
    "solution_test": (solution_test_job, _solution_test),
    "profiling": (profiling_job, _profiling),
}


@pytest.mark.parametrize("entry", list(_JOBS))
async def test_every_entry_point_checks_every_case_and_never_compares(
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    module, run = _JOBS[entry]
    scripted = _Scripted(
        monkeypatch, module, [_run(Verdict.AC, b"a\n"), _run(Verdict.AC, b"b\n"), _run(Verdict.AC, b"")], [AC, AC, AC]
    )

    await run(scripted)

    assert scripted.expected_outputs == [None, None, None]  # the comparator never runs
    assert scripted.checked_outputs == [b"a\n", b"b\n", b""]
    calls = scripted.db.record_output_checker_attempt.await_args_list
    assert [call.kwargs["target"] for call in calls] == [entry] * 3
    # One checker container serves every AC case, destroyed at the end.
    checker_acquires = [call for call in scripted.pool.acquire.await_args_list if call.args == ("python3",)]
    assert len(checker_acquires) == 2  # contestant + checker


@pytest.mark.parametrize("entry", ["contest", "arena", "profiling"])
@pytest.mark.parametrize("failure", [Verdict.TLE, Verdict.MLE, Verdict.OLE, Verdict.RE])
async def test_a_contestant_failure_never_starts_the_checker(
    monkeypatch: pytest.MonkeyPatch, entry: str, failure: Verdict
) -> None:
    module, run = _JOBS[entry]
    scripted = _Scripted(monkeypatch, module, [_run(Verdict.AC), _run(failure)], [AC])

    await run(scripted)

    assert scripted.checked_cases == [1]
    assert scripted.runs == []  # stopped after case 2


@pytest.mark.parametrize("entry", ["contest", "arena", "profiling"])
@pytest.mark.parametrize("rejection", [WA, PE])
async def test_a_checker_rejection_stops_the_judgment(
    monkeypatch: pytest.MonkeyPatch, entry: str, rejection: CheckerAttemptResult
) -> None:
    module, run = _JOBS[entry]
    scripted = _Scripted(monkeypatch, module, [_run(Verdict.AC), _run(Verdict.AC), _run(Verdict.AC)], [AC, rejection])

    await run(scripted)

    assert scripted.checked_cases == [1, 2]
    assert len(scripted.runs) == 1  # case 3 never ran


async def test_contest_records_the_checker_verdict_and_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, submission_job, [_run(Verdict.AC), _run(Verdict.AC)], [AC, PE])

    await _contest(scripted)

    verdicts = [call.kwargs["verdict"] for call in scripted.db.insert_test_result.await_args_list]
    assert verdicts == [Verdict.AC, Verdict.PE]
    attempt = scripted.db.insert_test_result.await_args_list[1].kwargs["case_attempt"]
    assert attempt.result.verdict is Verdict.PE  # the history row carries the checker's verdict
    assert scripted.db.set_judgment_done.await_args.kwargs["verdict"] is Verdict.PE


async def test_contest_contract_exit_fails_the_judgment_only(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, submission_job, [_run(Verdict.AC, b"7\n")], [CONTRACT])

    await _contest(scripted)

    result = scripted.db.insert_test_result.await_args.kwargs
    assert (result["verdict"], result["internal_failure"], result["stdout_excerpt"]) == (None, True, b"7\n")
    scripted.db.set_judgment_failed.assert_awaited_once()
    assert "exit code 3" in scripted.db.set_judgment_failed.await_args.args[1]
    scripted.db.set_judgment_done.assert_not_awaited()
    assert len(scripted.db.record_output_checker_attempt.await_args_list) == 1  # never retried


async def test_contest_second_crash_follows_the_interactive_retry_and_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, submission_job, [_run(Verdict.AC)], [CRASH, CRASH])

    with pytest.raises(JudgeOperationalError) as raised:
        await _contest(scripted)

    assert raised.value.reason is OperationalFailureReason.VALIDATOR_ABNORMAL_EXIT
    scripted.db.note_interactive_validator_failure.assert_awaited_once()
    scripted.db.set_judgment_failed.assert_not_awaited()
    assert scripted.db.insert_test_result.await_args.kwargs["internal_failure"] is True


async def test_contest_crash_then_success_continues(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, submission_job, [_run(Verdict.AC)] * 3, [CRASH, AC, AC, AC])

    await _contest(scripted)

    assert scripted.db.set_judgment_done.await_args.kwargs["verdict"] is Verdict.AC
    # The retry reused the captured output; the contestant ran once per case.
    assert scripted.checked_cases == [1, 1, 2, 3]
    assert scripted.runs == []


async def test_a_worker_fault_is_operational_and_never_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, arena_submission_job, [_run(Verdict.AC)], [LOCAL, CRASH])

    with pytest.raises(JudgeOperationalError) as raised:
        await _arena(scripted)

    assert raised.value.reason is OperationalFailureReason.INTERACTION
    scripted.db.contain_arena_validator_crash.assert_not_awaited()


async def test_arena_second_crash_contains_the_active_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, arena_submission_job, [_run(Verdict.AC)], [CRASH, CRASH])
    scripted.db.contain_arena_validator_crash = AsyncMock(return_value=["queued-1"])

    await _arena(scripted)

    kwargs = scripted.db.contain_arena_validator_crash.await_args.kwargs
    assert (kwargs["validator_language_id"], kwargs["validator_source"]) == (
        "python3",
        "print(0)",
    )
    scripted.db.set_arena_judgment_done.assert_not_awaited()


async def test_arena_contract_exit_fails_without_containment(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, arena_submission_job, [_run(Verdict.AC)], [CONTRACT])

    await _arena(scripted)

    scripted.db.set_arena_judgment_failed.assert_awaited_once()
    scripted.db.contain_arena_validator_crash.assert_not_awaited()


async def test_arena_stores_every_executed_checker_case(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, arena_submission_job, [_run(Verdict.AC), _run(Verdict.AC)], [AC, WA])
    recorded_before_compiling: list[int] = []

    async def compile_contestant(*_args: Any, **_kwargs: Any) -> CompileResult:
        recorded_before_compiling.append(scripted.db.record_arena_test_data_generation.await_count)
        return CompileResult(True, 0, "", b"bin")

    monkeypatch.setattr(arena_submission_job, "compile_submission", compile_contestant)

    await _arena(scripted)

    rows = [
        (call.kwargs["test_case_id"], call.kwargs["test_case_ordinal"], call.kwargs["verdict"])
        for call in scripted.db.insert_arena_test_result.await_args_list
    ]
    assert rows == [("tc-1", 1, Verdict.AC), ("tc-2", 2, Verdict.WA)]
    # The judgment records which publication of the test cases it ran (#14), as
    # soon as the snapshot is loaded: before compiling, which may end the job.
    scripted.db.record_arena_test_data_generation.assert_awaited_once_with(
        "judgment-1", "worker-1:attempt", _SNAPSHOT.artifact_generation
    )
    assert recorded_before_compiling == [1]


async def test_a_solution_test_runs_every_case_as_its_workflow_does(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(
        monkeypatch, solution_test_job, [_run(Verdict.AC), _run(Verdict.TLE), _run(Verdict.AC)], [WA, AC]
    )

    await _solution_test(scripted)

    verdicts = [call.kwargs["verdict"] for call in scripted.db.insert_solution_test_case_result.await_args_list]
    assert verdicts == [Verdict.WA, Verdict.TLE, Verdict.AC]
    # The reference, not an expected output, is what the case detail shows.
    excerpts = [
        call.kwargs["expected_output_excerpt"] for call in scripted.db.insert_solution_test_case_result.await_args_list
    ]
    assert excerpts == [b"1\n", b"", b""]
    # Aggregated like any solution test: every case ran, the worst verdict wins.
    assert scripted.db.set_solution_test_done.await_args.kwargs["verdict"] is Verdict.TLE


async def test_a_solution_test_checker_failure_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, solution_test_job, [_run(Verdict.AC)], [CRASH, CRASH])

    await _solution_test(scripted)

    scripted.db.set_solution_test_failed.assert_awaited_once()
    assert scripted.db.insert_solution_test_case_result.await_args.kwargs["internal_failure"] is True


async def test_profiling_publishes_limits_only_after_every_case_is_checker_ac(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, profiling_job, [_run(Verdict.AC)] * 3, [AC, AC, AC])

    await _profiling(scripted)

    scripted.db.set_profiling_done.assert_awaited_once()
    scripted.db.set_profiling_failed.assert_not_awaited()


async def test_profiling_rejection_and_internal_failure_are_told_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    rejected = _Scripted(monkeypatch, profiling_job, [_run(Verdict.AC)], [WA])
    await _profiling(rejected)
    assert "rejected by the output checker" in rejected.db.set_profiling_failed.await_args.args[1]

    failed = _Scripted(monkeypatch, profiling_job, [_run(Verdict.AC)], [CRASH, CRASH])
    await _profiling(failed)
    assert "Internal profiling failure" in failed.db.set_profiling_failed.await_args.args[1]
    assert failed.db.insert_profiling_case_result.await_args.kwargs["internal_failure"] is True
    failed.db.set_profiling_done.assert_not_awaited()


async def test_profiling_of_a_standard_problem_loads_no_checker(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted = _Scripted(monkeypatch, profiling_job, [_run(Verdict.AC)], [])
    scripted.db.load_test_case_snapshot = AsyncMock(return_value=make_snapshot(("tc-1", 1, b"1\n", b"1\n")))
    scripted.db.get_custom_validator_dispatch_state = AsyncMock(
        return_value=CustomValidatorDispatchState(ProblemValidatorType.STANDARD, None)
    )

    await _profiling(scripted)

    profiling_steps.prepare_custom_validator.assert_not_awaited()  # type: ignore[attr-defined]
    assert scripted.expected_outputs == [b"1\n"]
    scripted.db.set_profiling_done.assert_awaited_once()
