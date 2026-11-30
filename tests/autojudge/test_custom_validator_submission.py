#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

import signal
from collections.abc import Awaitable, Callable
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import docker.errors
import pytest

from autojudge import custom_validator_submission as service
from autojudge.box_registry import registry as box_registry
from autojudge.checker_case import PreparedOutputChecker
from autojudge.custom_validator_submission import CustomValidatorUnavailableError, PreparedCustomValidator
from autojudge.interactive_runner import InteractiveAttemptResult
from autojudge.interactive_transcript import InteractiveTranscript
from autojudge.interactive_verdict import InteractiveVerdict
from autojudge.operational import JudgeConfigurationError, JudgeOperationalError, OperationalFailureReason
from autojudge.pool import PoolExhaustedError, PoolShutdownError
from autojudge.sandbox import build_validator_isolate_command
from autojudge.types import (
    ActiveCustomValidator,
    ActiveOutputChecker,
    CompileResult,
    CustomValidatorDispatchState,
    ProblemLimits,
)
from shared.enumerations import CustomValidatorCrashReason, ProblemValidatorType, Verdict
from shared.language_registry import default_language_registry


def _result(
    verdict: Verdict | None,
    *,
    retryable: bool = False,
    crash: CustomValidatorCrashReason | None = None,
) -> InteractiveAttemptResult:
    return InteractiveAttemptResult(
        classification=InteractiveVerdict(verdict, retryable),
        contestant_exit_code=0,
        contestant_signal=None,
        validator_exit_code=0 if crash is None else None,
        validator_signal=None,
        transcript=InteractiveTranscript(lines=[], truncated=False),
        contestant_stderr_excerpt=b"",
        validator_stderr_excerpt=b"",
        contestant_output_bytes=0,
        crash_reason=crash,
    )


def _prepared() -> PreparedCustomValidator:
    language = default_language_registry()["python3"]
    return PreparedCustomValidator(
        language,
        CompileResult(success=True, exit_code=0, compile_log="", artifact_data=b"validator"),
    )


async def _run(
    *,
    pool: AsyncMock,
    db: AsyncMock,
    test_cases: list[tuple[int, bytes]] | None = None,
    domain: str = "contest",
    user_language_id: str = "python3",
    attempt_target: str = "submission",
    on_progress: Callable[[], Awaitable[None]] | None = None,
    judgment_id: str = "judgment",
    attempt_token: str | None = None,
    dispatch_id: str | None = None,
) -> tuple[InteractiveAttemptResult | None, CompileResult | None]:
    """Run the interactive judgment over ``test_cases`` (one case by default)."""
    return await service.run_custom_validator_submission(
        domain=domain,
        judgment_id=judgment_id,
        problem_id="problem",
        contestant_language=default_language_registry()["python3"],
        contestant_artifact=b"contestant",
        limits=ProblemLimits(1000, 65536, 16, 1024),
        test_cases=[(1, b"case-1\n")] if test_cases is None else test_cases,
        db=db,
        pool_manager=pool,
        language_registry=default_language_registry(),
        docker_client=Mock(),
        executor=Mock(),
        prepared=_prepared(),
        user_language_id=user_language_id,
        attempt_target=attempt_target,  # type: ignore[arg-type]
        dispatch_id=dispatch_id,
        on_progress=on_progress,
        attempt_token=attempt_token,
    )


def test_build_validator_environment_exposes_effective_limits() -> None:
    environment = service.build_validator_environment(
        limits=ProblemLimits(1000, 65536, 16, 4096),
        user_language_id="python3",
    )

    assert environment == {
        "PROBLEM_TIME_LIMIT": "1000",
        "PROBLEM_TIME_LIMIT_PER_RUN": "1000",
        "PROBLEM_REPETITIONS": "1",
        "PROBLEM_OUTPUT_LIMIT": "4096",
        "PROBLEM_MEMORY_LIMIT": "65536",
        "PROBLEM_PID_LIMIT": "16",
        "USER_LANGUAGE": "python3",
    }


def test_validator_time_limit_stays_the_whole_case_budget() -> None:
    """PROBLEM_TIME_LIMIT keeps its old meaning so deployed validators do not tighten.

    The stored limit became the time for one run. A validator already installed
    reads PROBLEM_TIME_LIMIT as the budget for the whole test case, so that is
    what it keeps reporting -- the per-run number is a separate variable.
    """
    environment = service.build_validator_environment(
        limits=ProblemLimits(200, 65536, 16, 4096, repetitions=5),
        user_language_id="python3",
    )

    assert environment["PROBLEM_TIME_LIMIT"] == "1000"
    assert environment["PROBLEM_TIME_LIMIT_PER_RUN"] == "200"
    assert environment["PROBLEM_REPETITIONS"] == "5"


def test_the_global_output_limit_is_a_ceiling_not_a_fallback() -> None:
    """A problem limit above NOCA_JUDGE_OUTPUT_LIMIT_BYTES is clamped to it."""
    environment = service.build_validator_environment(
        limits=ProblemLimits(1000, 65536, 16, service.settings.OUTPUT_LIMIT_BYTES * 2),
        user_language_id="python3",
    )

    assert environment["PROBLEM_OUTPUT_LIMIT"] == str(service.settings.OUTPUT_LIMIT_BYTES)


def test_validator_environment_is_forwarded_through_isolate() -> None:
    # isolate starts the sandboxed process with an empty environment, so variables set
    # on the enclosing Docker exec never reach the validator: they must be on its command.
    container = Mock(id="validator-container")
    box_registry.allocate(container.id)

    command = build_validator_isolate_command(
        container,
        default_language_registry()["python3"],
        # A value with spaces, quotes, and braces must survive as one argument.
        {"USER_LANGUAGE": 'c++ "23" {gnu}', "PROBLEM_TIME_LIMIT": "2000"},
    )

    assert '--env=USER_LANGUAGE=c++ "23" {gnu}' in command
    assert "--env=PROBLEM_TIME_LIMIT=2000" in command
    # Every variable must precede the "--" that ends isolate's own options.
    assert all(command.index(option) < command.index("--") for option in command if option.startswith("--env="))


#: The whole validator-environment contract; nothing else may be injected.
CONTRACT_VARIABLES = {
    "PROBLEM_TIME_LIMIT",
    "PROBLEM_TIME_LIMIT_PER_RUN",
    "PROBLEM_REPETITIONS",
    "PROBLEM_OUTPUT_LIMIT",
    "PROBLEM_MEMORY_LIMIT",
    "PROBLEM_PID_LIMIT",
    "USER_LANGUAGE",
}


def test_build_validator_environment_holds_only_the_submitted_language_contract() -> None:
    """The validator sees the seven contract variables and no other language's limits."""
    environment = service.build_validator_environment(
        limits=ProblemLimits(2000, 131072, 32, 4096, repetitions=3),
        user_language_id="cpp",
    )

    assert set(environment) == CONTRACT_VARIABLES
    assert environment == {
        # The whole case's budget: the 2000 ms per-run limit across three repetitions.
        "PROBLEM_TIME_LIMIT": "6000",
        "PROBLEM_TIME_LIMIT_PER_RUN": "2000",
        "PROBLEM_REPETITIONS": "3",
        "PROBLEM_OUTPUT_LIMIT": "4096",
        "PROBLEM_MEMORY_LIMIT": "131072",
        "PROBLEM_PID_LIMIT": "32",
        "USER_LANGUAGE": "cpp",
    }


@pytest.mark.asyncio
async def test_prepare_rejects_interactive_problem_without_active_revision() -> None:
    """An interactive problem with no valid revision fails closed.

    It is never allowed to fall through to the token comparator, which would
    judge it against test cases that carry no expected output.
    """
    db = AsyncMock()
    db.get_custom_validator_dispatch_state.return_value = CustomValidatorDispatchState(
        ProblemValidatorType.INTERACTIVE, None
    )
    with pytest.raises(CustomValidatorUnavailableError):
        await service.prepare_custom_validator(
            domain="contest",
            judgment_id="judgment",
            problem_id="problem",
            db=db,
            language_registry=default_language_registry(),
            docker_client=Mock(),
            executor=Mock(),
        )


@pytest.mark.asyncio
async def test_prepare_compiles_active_revision_for_each_submission(monkeypatch) -> None:
    db = AsyncMock()
    db.get_custom_validator_dispatch_state.return_value = CustomValidatorDispatchState(
        ProblemValidatorType.INTERACTIVE,
        ActiveCustomValidator("python3", "print('validator')"),
    )
    compile_submission = AsyncMock(return_value=CompileResult(True, 0, "", b"artifact"))
    monkeypatch.setattr(service, "compile_submission", compile_submission)

    prepared = await service.prepare_custom_validator(
        domain="arena",
        judgment_id="judgment",
        problem_id="problem",
        db=db,
        language_registry=default_language_registry(),
        docker_client=Mock(),
        executor=Mock(),
    )

    assert prepared is not None
    assert prepared.compile_result.artifact_data == b"artifact"
    compile_submission.assert_awaited_once()


@pytest.mark.asyncio
async def test_retries_no_clean_exit_once_with_fresh_containers(monkeypatch) -> None:
    run = AsyncMock(
        side_effect=[
            _result(None, retryable=True, crash=CustomValidatorCrashReason.SIGNAL),
            _result(Verdict.AC),
        ]
    )
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1", "c2", "v2"]
    db = AsyncMock()

    result, _ = await _run(pool=pool, db=db)

    assert result is not None and result.classification.verdict == Verdict.AC
    assert run.await_count == 2
    assert db.insert_interactive_attempt.await_count == 2
    # The failed attempt's containers are killed, so the retry takes a fresh pair.
    assert pool.release.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [Verdict.RE, Verdict.TLE, Verdict.MLE, Verdict.OLE])
async def test_clean_or_judge_limit_outcomes_are_not_retried(monkeypatch, verdict: Verdict) -> None:
    run = AsyncMock(return_value=_result(verdict))
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1"]

    result, _ = await _run(pool=pool, db=AsyncMock(), domain="arena")

    assert result is not None and result.classification.verdict == verdict
    assert run.await_count == 1


@pytest.mark.asyncio
async def test_startup_failure_is_persisted_retried_once_then_raised_as_operational(monkeypatch) -> None:
    """A bridge that never ran is the worker's failure, never the validator's."""
    monkeypatch.setattr(service, "run_docker_interaction", AsyncMock(side_effect=RuntimeError("start failed")))
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1", "c2", "v2"]
    db = AsyncMock()

    with pytest.raises(JudgeOperationalError) as raised:
        await _run(pool=pool, db=db, domain="arena", dispatch_id="dispatch")

    assert raised.value.reason is OperationalFailureReason.INTERACTION
    # Both attempts are still recorded, as STARTUP crashes with no conversation.
    assert db.insert_interactive_attempt.await_count == 2
    recorded = db.insert_interactive_attempt.await_args.kwargs["result"]
    assert recorded.crash_reason == CustomValidatorCrashReason.STARTUP
    assert recorded.transcript is None
    # Not a validator failure, so the dispatch is not marked as one.
    db.note_interactive_validator_failure.assert_not_awaited()
    assert pool.release.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (PoolExhaustedError("no containers"), OperationalFailureReason.POOL_EXHAUSTED),
        (PoolShutdownError("stopping"), OperationalFailureReason.POOL_SHUTDOWN),
        (docker.errors.ImageNotFound("gone"), OperationalFailureReason.MISSING_IMAGE),
        (TimeoutError(), OperationalFailureReason.INTERACTION),
    ],
)
async def test_container_pair_failures_are_typed_operational_failures(
    monkeypatch, error: Exception, reason: OperationalFailureReason
) -> None:
    run = AsyncMock()
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = error

    with pytest.raises(JudgeOperationalError) as raised:
        await _run(pool=pool, db=AsyncMock(), domain="arena")

    assert raised.value.reason is reason
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_transient_startup_failure_recovers_on_the_retry(monkeypatch) -> None:
    run = AsyncMock(side_effect=[RuntimeError("start failed"), _result(Verdict.AC)])
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1", "c2", "v2"]

    result, _ = await _run(pool=pool, db=AsyncMock(), domain="arena")

    assert result is not None and result.classification.verdict == Verdict.AC


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("crash", "validator_signal", "reason"),
    [
        (CustomValidatorCrashReason.COMMUNICATION, None, OperationalFailureReason.INTERACTION),
        (CustomValidatorCrashReason.SIGNAL, int(signal.SIGKILL), OperationalFailureReason.VALIDATOR_KILLED),
    ],
)
async def test_local_validator_outcomes_are_operational(
    monkeypatch,
    crash: CustomValidatorCrashReason,
    validator_signal: int | None,
    reason: OperationalFailureReason,
) -> None:
    failed = replace(_result(None, retryable=True, crash=crash), validator_signal=validator_signal)
    monkeypatch.setattr(service, "run_docker_interaction", AsyncMock(return_value=failed))
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1", "c2", "v2"]

    with pytest.raises(JudgeOperationalError) as raised:
        await _run(pool=pool, db=AsyncMock(), domain="arena")

    assert raised.value.reason is reason


def _segfault() -> InteractiveAttemptResult:
    return replace(
        _result(None, retryable=True, crash=CustomValidatorCrashReason.SIGNAL), validator_signal=int(signal.SIGSEGV)
    )


def _killed() -> InteractiveAttemptResult:
    return replace(
        _result(None, retryable=True, crash=CustomValidatorCrashReason.SIGNAL), validator_signal=int(signal.SIGKILL)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attempts", "reason"),
    [
        ([RuntimeError("Docker unavailable"), "segfault"], OperationalFailureReason.INTERACTION),
        (["killed", "segfault"], OperationalFailureReason.VALIDATOR_KILLED),
        (["segfault", RuntimeError("Docker unavailable")], OperationalFailureReason.INTERACTION),
        (["segfault", "killed"], OperationalFailureReason.VALIDATOR_KILLED),
    ],
)
async def test_one_local_failure_keeps_a_mixed_case_operational(
    monkeypatch, attempts: list[object], reason: OperationalFailureReason
) -> None:
    """Containment needs two validator failures; a local one never counts as either."""
    outcomes = {"segfault": _segfault(), "killed": _killed()}
    run = AsyncMock(side_effect=[outcomes[item] if isinstance(item, str) else item for item in attempts])
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1", "c2", "v2"]
    db = AsyncMock()

    with pytest.raises(JudgeOperationalError) as raised:
        await _run(pool=pool, db=db, domain="arena", dispatch_id="dispatch")

    assert raised.value.reason is reason
    assert run.await_count == 2
    db.note_interactive_validator_failure.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_local_failure_in_an_earlier_passing_case_is_forgotten(monkeypatch) -> None:
    """Only the case that ends the judgment decides it; a recovered case does not."""
    run = AsyncMock(side_effect=[RuntimeError("start failed"), _result(Verdict.AC), _segfault(), _segfault()])
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1", "c2", "v2", "c3", "v3"]
    db = AsyncMock()

    result, _ = await _run(
        pool=pool, db=db, domain="arena", dispatch_id="dispatch", test_cases=[(1, b"one\n"), (2, b"two\n")]
    )

    assert result is not None and result.classification.verdict is None
    db.note_interactive_validator_failure.assert_awaited_once_with("dispatch")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("crash", "validator_signal"),
    [
        (CustomValidatorCrashReason.SIGNAL, int(signal.SIGSEGV)),
        (CustomValidatorCrashReason.SIGNAL, int(signal.SIGABRT)),
        (CustomValidatorCrashReason.WATCHDOG, int(signal.SIGKILL)),
        (CustomValidatorCrashReason.WATCHDOG, None),
    ],
)
async def test_validator_attributable_failures_stay_verdictless_results(
    monkeypatch, crash: CustomValidatorCrashReason, validator_signal: int | None
) -> None:
    """A crashing or stalled validator is evidence about the problem, so it is returned."""
    failed = replace(_result(None, retryable=True, crash=crash), validator_signal=validator_signal)
    monkeypatch.setattr(service, "run_docker_interaction", AsyncMock(return_value=failed))
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1", "c2", "v2"]
    db = AsyncMock()

    result, _ = await _run(pool=pool, db=db, domain="arena", dispatch_id="dispatch")

    assert result is not None and result.classification.verdict is None
    db.note_interactive_validator_failure.assert_awaited_once_with("dispatch")


@pytest.mark.asyncio
async def test_prepare_reports_a_validator_language_missing_from_this_worker() -> None:
    db = AsyncMock()
    db.get_custom_validator_dispatch_state.return_value = CustomValidatorDispatchState(
        ProblemValidatorType.INTERACTIVE,
        ActiveCustomValidator("not-on-this-worker", "print('validator')"),
    )

    with pytest.raises(JudgeConfigurationError) as raised:
        await service.prepare_custom_validator(
            domain="arena",
            judgment_id="judgment",
            problem_id="problem",
            db=db,
            language_registry=default_language_registry(),
            docker_client=Mock(),
            executor=Mock(),
        )

    assert raised.value.reason is OperationalFailureReason.MISSING_LANGUAGE


@pytest.mark.asyncio
async def test_each_test_case_parametrizes_the_validator_until_all_pass(monkeypatch) -> None:
    run = AsyncMock(return_value=_result(Verdict.AC))
    monkeypatch.setattr(service, "run_docker_interaction", run)
    prepare = AsyncMock()
    monkeypatch.setattr(service, "prepare_interactive_containers", prepare)
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1"]
    db = AsyncMock()

    result, _ = await _run(
        pool=pool,
        db=db,
        test_cases=[(1, b"first\n"), (2, b"second\n"), (3, b"third\n")],
    )

    assert result is not None and result.classification.verdict == Verdict.AC
    assert run.await_count == 3
    assert [call.kwargs["testcase_input"] for call in run.await_args_list] == [b"first\n", b"second\n", b"third\n"]
    # One container pair judges the whole submission; artifacts are copied in once.
    assert pool.acquire.await_count == 2
    assert prepare.await_count == 1
    assert [call.kwargs["test_case_ordinal"] for call in db.insert_interactive_attempt.await_args_list] == [1, 2, 3]


@pytest.mark.asyncio
async def test_a_terminated_contestant_sends_the_next_case_to_a_fresh_pair(monkeypatch) -> None:
    """Terminating a lingering contestant kills its container, which the next case cannot reuse."""
    terminated = replace(_result(Verdict.AC), contestant_terminated=True)
    run = AsyncMock(side_effect=[terminated, _result(Verdict.AC)])
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1", "c2", "v2"]

    result, _ = await _run(pool=pool, db=AsyncMock(), test_cases=[(1, b"a\n"), (2, b"b\n")])

    assert result is not None and result.classification.verdict == Verdict.AC
    assert [call.kwargs["contestant_container_id"] for call in run.await_args_list] == ["c1", "c2"]
    assert pool.release.await_count == 4


@pytest.mark.asyncio
async def test_validator_environment_is_passed_to_each_interactive_attempt(monkeypatch) -> None:
    run = AsyncMock(return_value=_result(Verdict.AC))
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1"]

    result, _ = await _run(pool=pool, db=AsyncMock(), user_language_id="cpp")

    assert result is not None and result.classification.verdict == Verdict.AC
    environment = run.await_args.kwargs["validator_environment"]
    # Exactly the submitted language's contract, built from the limits _run passes.
    assert set(environment) == CONTRACT_VARIABLES
    assert environment["USER_LANGUAGE"] == "cpp"
    assert environment["PROBLEM_TIME_LIMIT"] == "1000"
    assert environment["PROBLEM_OUTPUT_LIMIT"] == "1024"


@pytest.mark.asyncio
async def test_iteration_stops_at_the_first_case_that_does_not_pass(monkeypatch) -> None:
    run = AsyncMock(side_effect=[_result(Verdict.AC), _result(Verdict.WA)])
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1"]
    db = AsyncMock()

    result, _ = await _run(pool=pool, db=db, test_cases=[(1, b"a\n"), (2, b"b\n"), (3, b"c\n")])

    assert result is not None and result.classification.verdict == Verdict.WA
    assert run.await_count == 2
    assert db.insert_interactive_attempt.await_args.kwargs["test_case_ordinal"] == 2


@pytest.mark.asyncio
async def test_resource_usage_is_the_worst_across_executed_cases(monkeypatch) -> None:
    first = replace(_result(Verdict.AC), wall_time_ms=90, memory_kb=4096)
    second = replace(_result(Verdict.WA), wall_time_ms=30, memory_kb=8192)
    monkeypatch.setattr(service, "run_docker_interaction", AsyncMock(side_effect=[first, second]))
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1"]

    result, _ = await _run(pool=pool, db=AsyncMock(), test_cases=[(1, b"a\n"), (2, b"b\n")])

    assert result is not None
    assert result.classification.verdict == Verdict.WA
    assert result.wall_time_ms == 90
    assert result.memory_kb == 8192


@pytest.mark.asyncio
async def test_a_problem_without_test_cases_cannot_be_judged() -> None:
    with pytest.raises(CustomValidatorUnavailableError):
        await _run(pool=AsyncMock(), db=AsyncMock(), test_cases=[])


@pytest.mark.asyncio
async def test_attempt_target_defaults_to_submission(monkeypatch) -> None:
    """The rename to `owner_id` must leave the real submission path unchanged.

    Every existing caller relies on this default, so a drift here would silently
    reroute real contestants' interactive attempts.
    """
    monkeypatch.setattr(service, "run_docker_interaction", AsyncMock(side_effect=[_result(Verdict.AC)]))
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1"]
    db = AsyncMock()

    await _run(pool=pool, db=db)

    kwargs = db.insert_interactive_attempt.await_args.kwargs
    assert kwargs["attempt_target"] == "submission"
    assert kwargs["owner_id"] == "judgment"
    assert kwargs["domain"] == "contest"


@pytest.mark.asyncio
async def test_attempt_target_is_threaded_through_the_real_replay_loop(monkeypatch) -> None:
    """A solution test drives this same production loop, not a stand-in.

    `domain` still selects the contest validator schema; `attempt_target` is the
    independent axis choosing which table family owns the attempts.
    """
    run = AsyncMock(side_effect=[_result(Verdict.AC), _result(Verdict.WA)])
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = ["c1", "v1"]
    db = AsyncMock()

    result, _ = await _run(
        pool=pool,
        db=db,
        test_cases=[(1, b"a\n"), (2, b"b\n"), (3, b"c\n")],
        attempt_target="solution_test",
    )

    # Stop-on-first-non-AC, proven against the production loop.
    assert result is not None and result.classification.verdict == Verdict.WA
    assert run.await_count == 2

    calls = db.insert_interactive_attempt.await_args_list
    assert [call.kwargs["test_case_ordinal"] for call in calls] == [1, 2]
    assert all(call.kwargs["attempt_target"] == "solution_test" for call in calls)
    assert all(call.kwargs["domain"] == "contest" for call in calls)
    assert all(call.kwargs["owner_id"] == "judgment" for call in calls)


@pytest.mark.asyncio
async def test_prepare_returns_none_for_a_standard_problem_carrying_a_stale_validator() -> None:
    """A standard problem dispatches as standard whatever the validator table holds.

    ``None`` is what routes the submission to the token comparator, which is
    correct here and is decided by the stored strategy alone.
    """
    db = AsyncMock()
    db.get_custom_validator_dispatch_state.return_value = CustomValidatorDispatchState(
        ProblemValidatorType.STANDARD,
        ActiveCustomValidator("python3", "print('stale')"),
    )

    prepared = await service.prepare_custom_validator(
        domain="contest",
        judgment_id="judgment",
        problem_id="problem",
        db=db,
        language_registry=default_language_registry(),
        docker_client=Mock(),
        executor=Mock(),
    )

    assert prepared is None


@pytest.mark.asyncio
async def test_prepare_never_sends_an_output_checker_problem_to_the_comparator() -> None:
    """An output-checker problem without a usable checker fails instead of reaching the comparator."""
    db = AsyncMock()
    db.get_custom_validator_dispatch_state.return_value = CustomValidatorDispatchState(
        ProblemValidatorType.OUTPUT_CHECKER, None
    )

    with pytest.raises(CustomValidatorUnavailableError, match="no active valid checker"):
        await service.prepare_custom_validator(
            domain="contest",
            judgment_id="judgment",
            problem_id="problem",
            db=db,
            language_registry=default_language_registry(),
            docker_client=Mock(),
            executor=Mock(),
        )


@pytest.mark.asyncio
async def test_prepare_compiles_the_active_checker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A valid active checker is compiled once for the job."""
    db = AsyncMock()
    db.get_custom_validator_dispatch_state.return_value = CustomValidatorDispatchState(
        ProblemValidatorType.OUTPUT_CHECKER, None, checker=ActiveOutputChecker("python3", "print('chk')")
    )
    compile_submission = AsyncMock(return_value=CompileResult(True, 0, "", b"artifact"))
    monkeypatch.setattr(service, "compile_submission", compile_submission)

    prepared = await service.prepare_custom_validator(
        domain="arena",
        judgment_id="judgment",
        problem_id="problem",
        db=db,
        language_registry=default_language_registry(),
        docker_client=Mock(),
        executor=Mock(),
    )

    assert isinstance(prepared, PreparedOutputChecker)
    assert prepared.language.id == "python3"
    assert prepared.source_code == "print('chk')"
    assert prepared.compiled
    compile_submission.assert_awaited_once()
    assert compile_submission.await_args.args[0].source_code == "print('chk')"


@pytest.mark.asyncio
async def test_a_checker_language_missing_on_this_worker_is_a_configuration_error() -> None:
    """The checker's language absent from the local registry is the worker's gap, not the problem's."""
    db = AsyncMock()
    db.get_custom_validator_dispatch_state.return_value = CustomValidatorDispatchState(
        ProblemValidatorType.OUTPUT_CHECKER, None, checker=ActiveOutputChecker("cobol-85", "x")
    )

    with pytest.raises(JudgeConfigurationError) as raised:
        await service.prepare_custom_validator(
            domain="contest",
            judgment_id="judgment",
            problem_id="problem",
            db=db,
            language_registry=default_language_registry(),
            docker_client=Mock(),
            executor=Mock(),
        )
    assert raised.value.reason is OperationalFailureReason.MISSING_LANGUAGE
