#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-submission compilation and execution of active custom validators.

The validator is parametrized by test-case input: one container pair judges the
whole submission, replaying the conversation once per test case with that case's
input fed to the validator's stdin. The first case that does not end ``AC`` stops
the iteration and its verdict is the submission's verdict.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

import docker

from autojudge.checker_case import PreparedOutputChecker
from autojudge.compiler import compile_submission
from autojudge.config import settings
from autojudge.db import DatabaseAccess
from autojudge.interactive_failure import interactive_operational_failure
from autojudge.interactive_metrics import CaseAttemptTiming, elapsed_ms
from autojudge.interactive_runner import (
    InteractiveAttemptResult,
    prepare_interactive_containers,
    run_docker_interaction,
)
from autojudge.interactive_timeouts import INTERACTIVE_WATCHDOG_GRACE_SECONDS
from autojudge.interactive_verdict import InteractiveVerdict
from autojudge.operational import JudgeConfigurationError, JudgeOperationalError, OperationalFailureReason
from autojudge.pool import PoolManager
from autojudge.types import (
    CompileResult,
    CustomValidatorDispatchState,
    ProblemLimits,
    SubmissionSource,
    case_budget_ms,
)
from shared.enumerations import (
    CustomValidatorCrashReason,
    Verdict,
)
from shared.language_registry import LanguageConfig, get_language

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedCustomValidator:
    """Dispatch-time validator language and per-submission compilation."""

    language: LanguageConfig
    compile_result: CompileResult
    source_code: str | None = None


class CustomValidatorUnavailableError(RuntimeError):
    """Raised when a configured validator has no active valid revision."""


def build_validator_environment(*, limits: ProblemLimits, user_language_id: str) -> dict[str, str]:
    """Build environment variables exposed to the trusted validator process.

    The validator sees only the submitted language and that language's
    effective limits: the seven variables below are the whole contract. Limits
    of the contest's other languages are never exposed, so a validator cannot
    come to depend on which unrelated languages are enabled.

    ``PROBLEM_TIME_LIMIT`` keeps meaning the budget for one whole test case.
    The stored limit became a per-repetition value, but validators already
    deployed read this variable as the total, and no amount of documentation
    reaches a validator source that is already installed -- so the total is
    computed here rather than the meaning being changed underneath them. The
    per-run limit and the repetition count are exposed as their own variables
    for validators that want them.

    Args:
        limits: Effective limits of the submitted language, already resolved
            from its per-language row or the problem-level fallback.
        user_language_id: Registry ID of the submitted language.

    Returns:
        dict[str, str]: The seven contract variables, keyed by name.
    """
    return {
        "PROBLEM_TIME_LIMIT": str(case_budget_ms(limits)),
        "PROBLEM_TIME_LIMIT_PER_RUN": str(limits.time_limit_ms),
        "PROBLEM_REPETITIONS": str(max(1, limits.repetitions)),
        "PROBLEM_OUTPUT_LIMIT": str(min(limits.output_limit_in_bytes, settings.OUTPUT_LIMIT_BYTES)),
        "PROBLEM_MEMORY_LIMIT": str(limits.memory_limit_kb),
        "PROBLEM_PID_LIMIT": str(limits.pids_limit),
        "USER_LANGUAGE": user_language_id,
    }


async def prepare_custom_validator(
    *,
    domain: str,
    judgment_id: str,
    problem_id: str,
    db: DatabaseAccess,
    language_registry: dict[str, LanguageConfig],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    dispatch_state: CustomValidatorDispatchState | None = None,
) -> PreparedCustomValidator | PreparedOutputChecker | None:
    """Load and compile the active revision before contestant compilation.

    Returns ``None`` only for a standard problem, which is what routes an
    ordinary submission to the token comparator. An output-checker problem
    loads the active checker's language and source and compiles it once for the
    job. An unavailable checker raises an error.

    Raises:
        CustomValidatorUnavailableError: If the problem has no active valid
            validator or checker.
        JudgeConfigurationError: If this worker's registry lacks the validator's
            language -- a local configuration gap, not a problem defect.
    """
    state = (
        dispatch_state
        if dispatch_state is not None
        else await db.get_custom_validator_dispatch_state(domain, problem_id)
    )
    if not isinstance(state, CustomValidatorDispatchState):
        return None
    if state.is_output_checker:
        if state.checker is None:
            raise CustomValidatorUnavailableError("This output-checker problem has no active valid checker.")
        try:
            checker_language = get_language(language_registry, state.checker.language_id)
        except KeyError as exc:
            raise JudgeConfigurationError(OperationalFailureReason.MISSING_LANGUAGE, str(exc)) from exc
        checker_compile = await compile_submission(
            SubmissionSource(judgment_id, f"checker-{judgment_id}", state.checker.source_code),
            checker_language,
            docker_client,
            executor,
        )
        return PreparedOutputChecker(checker_language, checker_compile, state.checker.source_code)
    if not state.is_interactive:
        return None
    if state.active is None:
        message = "This interactive problem has no active valid validator revision."
        raise CustomValidatorUnavailableError(message)
    try:
        language = get_language(language_registry, state.active.language_id)
    except KeyError as exc:
        raise JudgeConfigurationError(OperationalFailureReason.MISSING_LANGUAGE, str(exc)) from exc
    compile_result = await compile_submission(
        SubmissionSource(judgment_id, f"validator-{judgment_id}", state.active.source_code),
        language,
        docker_client,
        executor,
    )
    return PreparedCustomValidator(language, compile_result, state.active.source_code)


class _ContainerPair:
    """One contestant/validator container pair, reused across test cases."""

    def __init__(
        self,
        *,
        pool_manager: PoolManager,
        contestant_language: LanguageConfig,
        validator_language: LanguageConfig,
        contestant_artifact: bytes,
        validator_artifact: bytes,
        docker_client: docker.DockerClient,
        executor: ThreadPoolExecutor,
    ) -> None:
        self._pool_manager = pool_manager
        self._contestant_language = contestant_language
        self._validator_language = validator_language
        self._contestant_artifact = contestant_artifact
        self._validator_artifact = validator_artifact
        self._docker_client = docker_client
        self._executor = executor
        self._pair: tuple[str, str] | None = None

    async def acquire(self) -> tuple[str, str]:
        """Return the prepared pair, acquiring and seeding one when missing."""
        if self._pair is not None:
            return self._pair
        contestant_container = await self._pool_manager.acquire(self._contestant_language.id)
        try:
            validator_container = await self._pool_manager.acquire(self._validator_language.id)
        except BaseException:
            with suppress(Exception):
                await self._pool_manager.release(contestant_container)
            raise
        self._pair = (contestant_container, validator_container)
        try:
            await prepare_interactive_containers(
                contestant_container_id=contestant_container,
                validator_container_id=validator_container,
                contestant_language=self._contestant_language,
                validator_language=self._validator_language,
                contestant_artifact=self._contestant_artifact,
                validator_artifact=self._validator_artifact,
                docker_client=self._docker_client,
                executor=self._executor,
            )
        except BaseException:
            await self.discard()
            raise
        return self._pair

    async def discard(self) -> None:
        """Release the pair so the next case starts on fresh containers."""
        pair, self._pair = self._pair, None
        if pair is None:
            return
        for container_id in pair:
            with suppress(Exception):
                await self._pool_manager.release(container_id)


def _crash_result(exc: BaseException) -> InteractiveAttemptResult:
    """Synthesize a retryable failure for an attempt whose bridge never ran."""
    message = str(exc).encode("utf-8", errors="replace")[:16_384]
    crash_reason = (
        CustomValidatorCrashReason.WATCHDOG if isinstance(exc, TimeoutError) else CustomValidatorCrashReason.STARTUP
    )
    # The bridge never ran, so there is no conversation to record.
    return InteractiveAttemptResult(
        classification=InteractiveVerdict(None, True),
        contestant_exit_code=None,
        contestant_signal=None,
        validator_exit_code=None,
        validator_signal=None,
        transcript=None,
        contestant_stderr_excerpt=b"",
        validator_stderr_excerpt=message,
        contestant_output_bytes=0,
        crash_reason=crash_reason,
    )


def _peak(current: int | None, candidate: int | None) -> int | None:
    """Return the larger of two optional resource readings."""
    if current is None:
        return candidate
    if candidate is None:
        return current
    return max(current, candidate)


async def _judge_test_case(
    *,
    domain: str,
    judgment_id: str,
    attempt_target: Literal["submission", "solution_test"],
    attempt_token: str | None,
    ordinal: int,
    testcase_input: bytes,
    containers: _ContainerPair,
    contestant_language: LanguageConfig,
    validator_language: LanguageConfig,
    limits: ProblemLimits,
    db: DatabaseAccess,
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    validator_environment: dict[str, str],
    on_progress: Callable[[], Awaitable[None]] | None,
    dispatch_id: str | None,
) -> tuple[InteractiveAttemptResult, JudgeOperationalError | None]:
    """Run one test case, retrying once when the validator does not exit cleanly.

    Each attempt is classified on its own. A verdictless case is blamed on the
    validator only when both attempts failed by its fault: one local failure
    (see :mod:`autojudge.interactive_failure`) makes the whole case an
    operational failure, even if the other attempt crashed the validator.

    ``dispatch_id`` enables the per-attempt metrics row. Its duration starts
    before acquiring the container pair and ends once the result is finalized,
    so it excludes the progress refresh and the database write.

    Returns:
        The final attempt's result, and the latest local failure among the
        attempts when the case ended without a verdict, else ``None``.
    """
    result = _crash_result(RuntimeError("No interactive attempt ran."))
    operational_failure: JudgeOperationalError | None = None
    for attempt_number in (1, 2):
        if on_progress is not None:
            await on_progress()
        started_at = datetime.now(UTC)
        started = time.monotonic()
        acquire_ms = 0
        infrastructure_error: BaseException | None = None
        try:
            contestant_container, validator_container = await containers.acquire()
            acquire_ms = elapsed_ms(started)
            result = await asyncio.wait_for(
                run_docker_interaction(
                    contestant_container_id=contestant_container,
                    validator_container_id=validator_container,
                    contestant_language=contestant_language,
                    validator_language=validator_language,
                    testcase_input=testcase_input,
                    limits=limits,
                    docker_client=docker_client,
                    executor=executor,
                    output_limit_bytes=min(limits.output_limit_in_bytes, settings.OUTPUT_LIMIT_BYTES),
                    watchdog_seconds=settings.CUSTOM_VALIDATOR_WATCHDOG_SECONDS,
                    validator_environment=validator_environment,
                ),
                timeout=settings.CUSTOM_VALIDATOR_WATCHDOG_SECONDS + INTERACTIVE_WATCHDOG_GRACE_SECONDS,
            )
        except Exception as exc:
            result = _crash_result(exc)
            infrastructure_error = exc
        attempt_failure = interactive_operational_failure(result, infrastructure_error)
        if attempt_failure is not None:
            attempt_failure.__cause__ = infrastructure_error
            operational_failure = attempt_failure
        case_timing = None
        if dispatch_id is not None:
            case_timing = CaseAttemptTiming(
                dispatch_id=dispatch_id,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                duration_ms=elapsed_ms(started),
                acquire_ms=acquire_ms,
            )
        # Attempt 1 clears the rows of any earlier case, so a judgment only ever
        # retains the attempts of the last executed case.
        await db.insert_interactive_attempt(
            domain=domain,
            owner_id=judgment_id,
            attempt_number=attempt_number,
            test_case_ordinal=ordinal,
            result=result,
            attempt_target=attempt_target,
            attempt_token=attempt_token,
            case_timing=case_timing,
        )
        if on_progress is not None:
            await on_progress()
        if result.contestant_terminated:
            # Terminating a contestant that outlived the validator kills its container,
            # so a following case needs a fresh pair.
            await containers.discard()
        if not result.classification.retryable_validator_failure:
            break
        # An unclean exit leaves both containers killed, so a retry needs a fresh pair.
        await containers.discard()
    if result.classification.verdict is not None:
        # The retry recovered from the earlier failure.
        return result, None
    return result, operational_failure


async def run_custom_validator_submission(
    *,
    domain: str,
    judgment_id: str,
    problem_id: str,
    contestant_language: LanguageConfig,
    contestant_artifact: bytes,
    limits: ProblemLimits,
    test_cases: list[tuple[int, bytes]],
    db: DatabaseAccess,
    pool_manager: PoolManager,
    language_registry: dict[str, LanguageConfig],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    prepared: PreparedCustomValidator | PreparedOutputChecker | None,
    user_language_id: str,
    attempt_target: Literal["submission", "solution_test"] = "submission",
    attempt_token: str | None = None,
    on_progress: Callable[[], Awaitable[None]] | None = None,
    dispatch_id: str | None = None,
) -> tuple[InteractiveAttemptResult | None, CompileResult | None]:
    """Replay the validator once per test case until one does not end ``AC``.

    Args:
        test_cases: Ordered ``(ordinal, input_bytes)`` cases parametrizing the
            validator. Must not be empty; callers gate that before dispatching.
        attempt_target: Whether the recorded attempts belong to a real judgment
            or to a non-scoring solution-test run. Independent of ``domain``,
            which selects the contest-vs-arena validator schema.
        attempt_token: Claim stamped by this attempt's dispatch, so a transcript
            is only recorded while this attempt still owns the judgment.
        on_progress: Renew queue ownership at case-attempt boundaries. Failures
            propagate to dispatch; no background heartbeat keeps stalled work alive.
        dispatch_id: The ``judge_dispatches`` row the caller opened when it
            claimed the run. When given, the flow stamps the start of its case
            loop and adds one metrics row per case attempt. The dispatch stays
            open; ``dispatch_job`` closes it after the owner's terminal write.

    Returns:
        The last executed case's result, carrying the worst wall time and memory
        seen across the executed cases, plus the validator's compilation.

    Raises:
        CustomValidatorUnavailableError: If the problem has no test cases.
        JudgeOperationalError: If a case ended without a verdict for a reason
            local to this worker, after its retry; see
            :mod:`autojudge.interactive_failure`. A validator-attributable
            failure is returned as a verdictless result instead.
    """
    if not isinstance(prepared, PreparedCustomValidator):
        # Standard and output-checker problems run the ordinary case loop.
        return None, None
    validator_language = prepared.language
    validator_compile = prepared.compile_result
    if not validator_compile.success or validator_compile.artifact_data is None:
        return None, validator_compile
    if not test_cases:
        raise CustomValidatorUnavailableError("A custom-validator problem must have at least one test case.")

    containers = _ContainerPair(
        pool_manager=pool_manager,
        contestant_language=contestant_language,
        validator_language=validator_language,
        contestant_artifact=contestant_artifact,
        validator_artifact=validator_compile.artifact_data,
        docker_client=docker_client,
        executor=executor,
    )
    validator_environment = build_validator_environment(limits=limits, user_language_id=user_language_id)
    if dispatch_id is not None:
        await db.mark_dispatch_cases_started(dispatch_id)
    result = _crash_result(RuntimeError("No interactive attempt ran."))
    operational_failure: JudgeOperationalError | None = None
    worst_wall_time_ms: int | None = None
    worst_memory_kb: int | None = None
    try:
        for ordinal, testcase_input in test_cases:
            result, operational_failure = await _judge_test_case(
                domain=domain,
                judgment_id=judgment_id,
                attempt_target=attempt_target,
                attempt_token=attempt_token,
                ordinal=ordinal,
                testcase_input=testcase_input,
                containers=containers,
                contestant_language=contestant_language,
                validator_language=validator_language,
                limits=limits,
                db=db,
                docker_client=docker_client,
                executor=executor,
                validator_environment=validator_environment,
                on_progress=on_progress,
                dispatch_id=dispatch_id,
            )
            worst_wall_time_ms = _peak(worst_wall_time_ms, result.wall_time_ms)
            worst_memory_kb = _peak(worst_memory_kb, result.memory_kb)
            if result.classification.verdict != Verdict.AC:
                break
    finally:
        await containers.discard()
    if operational_failure is not None:
        # Its cause was attached when the attempt failed.
        raise operational_failure
    if dispatch_id is not None and result.classification.verdict is None:
        try:
            await db.note_interactive_validator_failure(dispatch_id)
        except Exception:
            logger.exception("Could not note the validator failure of interactive dispatch %s", dispatch_id)

    return (
        replace(result, wall_time_ms=worst_wall_time_ms, memory_kb=worst_memory_kb),
        validator_compile,
    )
