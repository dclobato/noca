#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Check one test case with the job's output checker: attempts, retry, container (#381).

Every judging loop -- Contest, Arena, solution test, profiling -- calls
:meth:`OutputCheckerJudge.check` once per case whose every repetition ran
cleanly, with the last repetition's complete stdout. None of them grows its own
retry or correctness rule.

**Retry rule** (the interactive validator's, #368): any attempt 1 without a clean
exit -- staging failure, worker fault or checker crash -- is retried once in a
fresh container with the same captured output; the contestant is neither
recompiled nor re-run. A clean attempt-2 exit decides the case and the earlier
failure is forgotten. A case that still has no clean exit is:

* operational when either attempt was the worker's fault (never contained);
* a staging failure when either attempt could not stage (never contained);
* a checker crash only when both attempts crashed by the checker's own fault.

A clean exit without a verdict (code 3 or an undocumented code) is never retried.

**Container lifecycle**: one checker container per job, acquired on the first
attempt with the compiled checker copied in once; reused for the next case only
after a clean ``AC``; discarded (destroyed) after anything else and before a
retry; destroyed by :meth:`OutputCheckerJudge.close` at the end of the job. A
container is never returned to the pool.

The module never imports ``autojudge.db``: the attempt writer is injected.
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum

import docker

from autojudge.checker_runner import CheckerAttemptResult, run_checker_attempt
from autojudge.checker_verdict import OPERATIONAL_FAILURE, CheckerOutcomeKind
from autojudge.container_io import _put_bytes
from autojudge.interactive_failure import operational_reason_for_exception
from autojudge.languages import LanguageConfig
from autojudge.operational import JudgeConfigurationError, JudgeOperationalError, OperationalFailureReason
from autojudge.pool import PoolManager
from autojudge.testcase_snapshot import SnapshotCase
from autojudge.types import CompileResult
from shared.enumerations import OutputCheckerFailureReason, Verdict


@dataclass(frozen=True)
class PreparedOutputChecker:
    """The active checker, loaded at dispatch and compiled once for the job."""

    language: LanguageConfig
    compile_result: CompileResult
    source_code: str

    @property
    def compiled(self) -> bool:
        """Whether the per-job compilation produced an artifact."""
        return self.compile_result.success and self.compile_result.artifact_data is not None


@dataclass(frozen=True)
class CheckerAttemptRecord:
    """One attempt, as the attempt writer persists it."""

    test_case_ordinal: int
    attempt_number: int
    result: CheckerAttemptResult


RecordCheckerAttempt = Callable[[CheckerAttemptRecord], Awaitable[None]]
Progress = Callable[[], Awaitable[None]]


class CheckerFailure(StrEnum):
    """Why a checked case ended without a verdict."""

    CONTRACT = "contract"  # exit 3 or an undocumented clean exit; the job fails
    CRASH = "crash"  # both attempts crashed by the checker's fault; contained per domain
    STAGING = "staging"  # the inputs could not be staged twice; operational
    OPERATIONAL = "operational"  # the worker failed; operational


@dataclass(frozen=True)
class CheckedCase:
    """The checker's decision for one case.

    Exactly one of ``verdict`` (AC, WA or PE) and ``failure`` is set.
    ``operational_error`` is set for ``STAGING`` and ``OPERATIONAL``: raise it.
    """

    verdict: Verdict | None
    failure: CheckerFailure | None = None
    operational_error: JudgeOperationalError | None = None
    last_attempt: CheckerAttemptResult | None = None

    @property
    def failure_message(self) -> str:
        """A staff-facing summary of an internal checker failure."""
        attempt = self.last_attempt
        if self.failure is CheckerFailure.CONTRACT and attempt is not None:
            if attempt.classification.failure_reason is OutputCheckerFailureReason.CONTRACT_EXIT:
                return "The output checker reported a contract error (exit code 3)."
            return f"The output checker exited with undocumented code {attempt.exit_code}."
        if self.failure is CheckerFailure.CRASH:
            return "The output checker failed twice without a clean exit."
        if self.failure is CheckerFailure.STAGING:
            return "The output checker's inputs could not be staged after a retry."
        return "The output checker could not run on this worker."


class CheckerContainer:
    """The job's single checker container, with the compiled checker copied in."""

    def __init__(
        self,
        *,
        pool_manager: PoolManager,
        language: LanguageConfig,
        artifact: bytes,
        docker_client: docker.DockerClient,
        executor: ThreadPoolExecutor,
    ) -> None:
        self._pool_manager = pool_manager
        self._language = language
        self._artifact = artifact
        self._docker_client = docker_client
        self._executor = executor
        self._container_id: str | None = None

    async def acquire(self) -> str:
        """Return the held container, acquiring and seeding one when none is held."""
        if self._container_id is not None:
            return self._container_id
        container_id = await self._pool_manager.acquire(self._language.id)
        self._container_id = container_id
        try:
            loop = asyncio.get_running_loop()
            container = await loop.run_in_executor(self._executor, self._docker_client.containers.get, container_id)
            await loop.run_in_executor(
                self._executor, _put_bytes, container, self._artifact, self._language.artifact_path
            )
        except BaseException:
            await self.discard()
            raise
        return container_id

    async def discard(self) -> None:
        """Destroy the held container, if any, so the next attempt starts fresh."""
        container_id, self._container_id = self._container_id, None
        if container_id is not None:
            with suppress(Exception):
                await self._pool_manager.release(container_id)


def _operational_error(attempts: list[CheckerAttemptResult]) -> JudgeOperationalError | None:
    """Return the failure to raise when a worker fault or staging failure blocked the case."""
    local = [attempt for attempt in attempts if attempt.classification.kind is CheckerOutcomeKind.LOCAL]
    if local:
        attempt = local[-1]
        reason_code = attempt.classification.failure_reason
        if reason_code is OutputCheckerFailureReason.COMMUNICATION:
            error = JudgeOperationalError(
                OperationalFailureReason.INTERACTION,
                "The output checker's stream or isolate metadata failed on this worker",
            )
        elif attempt.error is None and attempt.exit_signal == signal.SIGKILL:
            error = JudgeOperationalError(
                OperationalFailureReason.VALIDATOR_KILLED,
                "The output checker was killed by SIGKILL from outside isolate",
            )
        else:
            reason = (
                operational_reason_for_exception(attempt.error)
                if attempt.error is not None
                else OperationalFailureReason.INTERACTION
            )
            error_type = (
                JudgeConfigurationError
                if reason in (OperationalFailureReason.MISSING_IMAGE, OperationalFailureReason.MISSING_LANGUAGE)
                else JudgeOperationalError
            )
            error = error_type(reason, f"Output checker infrastructure failed: {attempt.error}")
        error.__cause__ = attempt.error
        return error
    staging = [attempt for attempt in attempts if attempt.classification.kind is CheckerOutcomeKind.STAGING]
    if staging:
        error = JudgeOperationalError(
            OperationalFailureReason.CHECKER_STAGING,
            f"Output checker inputs could not be staged: {staging[-1].error}",
        )
        error.__cause__ = staging[-1].error
        return error
    return None


class OutputCheckerJudge:
    """Checks cases for one job with one prepared checker and one container."""

    def __init__(
        self,
        *,
        checker: PreparedOutputChecker,
        environment: dict[str, str],
        pool_manager: PoolManager,
        record_attempt: RecordCheckerAttempt,
        on_progress: Progress | None,
        docker_client: docker.DockerClient,
        executor: ThreadPoolExecutor,
        watchdog_seconds: float,
    ) -> None:
        if checker.compile_result.artifact_data is None:
            raise ValueError("The output checker must be compiled before judging")
        self._checker = checker
        self._environment = environment
        self._record_attempt = record_attempt
        self._on_progress = on_progress
        self._docker_client = docker_client
        self._executor = executor
        self._watchdog_seconds = watchdog_seconds
        self._container = CheckerContainer(
            pool_manager=pool_manager,
            language=checker.language,
            artifact=checker.compile_result.artifact_data,
            docker_client=docker_client,
            executor=executor,
        )

    async def _attempt(self, case: SnapshotCase, contestant_output: bytes) -> CheckerAttemptResult:
        """Run one attempt, folding a failure to obtain a container into a worker fault."""
        try:
            container_id = await self._container.acquire()
        except Exception as exc:
            return CheckerAttemptResult(OPERATIONAL_FAILURE, error=exc)
        return await run_checker_attempt(
            container_id=container_id,
            language=self._checker.language,
            case=case,
            contestant_output=contestant_output,
            environment=self._environment,
            docker_client=self._docker_client,
            executor=self._executor,
            watchdog_seconds=self._watchdog_seconds,
        )

    async def check(self, case: SnapshotCase, contestant_output: bytes) -> CheckedCase:
        """Check one case, retrying once after an attempt without a clean exit.

        Every attempt is recorded before the next step, so a crash's row exists
        before its container is discarded.

        Raises:
            JudgmentOwnershipLost: If the attempt writer finds the claim gone.
        """
        attempts: list[CheckerAttemptResult] = []
        for attempt_number in (1, 2):
            if self._on_progress is not None:
                await self._on_progress()
            result = await self._attempt(case, contestant_output)
            attempts.append(result)
            await self._record_attempt(CheckerAttemptRecord(case.ordinal, attempt_number, result))
            if result.classification.verdict is not Verdict.AC:
                await self._container.discard()
            if not result.classification.retryable:
                break
        final = attempts[-1]
        if final.classification.kind is CheckerOutcomeKind.VERDICT:
            return CheckedCase(verdict=final.classification.verdict, last_attempt=final)
        if final.classification.kind is CheckerOutcomeKind.CONTRACT:
            return CheckedCase(verdict=None, failure=CheckerFailure.CONTRACT, last_attempt=final)
        operational = _operational_error(attempts)
        if operational is not None:
            failure = (
                CheckerFailure.OPERATIONAL
                if operational.reason is not OperationalFailureReason.CHECKER_STAGING
                else CheckerFailure.STAGING
            )
            return CheckedCase(verdict=None, failure=failure, operational_error=operational, last_attempt=final)
        return CheckedCase(verdict=None, failure=CheckerFailure.CRASH, last_attempt=final)

    async def close(self) -> None:
        """Destroy the checker container at the end of the job."""
        await self._container.discard()
