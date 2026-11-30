#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
Submission job processing pipeline.

Provides:
- load_job_snapshot()       — read a judgment's job-local test cases after its claim
- process_submission_job()  — full compile → run → publish pipeline for one submission
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial

import docker
import valkey.asyncio as aiovalkey

from autojudge.checker_case import CheckedCase, CheckerFailure
from autojudge.checker_wiring import build_checker_judge, case_verdict, check_repeated_case, checked_case_attempt
from autojudge.compiler import compile_submission
from autojudge.config import settings
from autojudge.custom_validator_submission import (
    CustomValidatorUnavailableError,
    prepare_custom_validator,
    run_custom_validator_submission,
)
from autojudge.db import DatabaseAccess
from autojudge.languages import LanguageConfig
from autojudge.metrics import SUBMISSION_DURATION_SECONDS, TEST_CASES_RUN_TOTAL, VERDICTS_TOTAL
from autojudge.operational import JudgeConfigurationError, JudgeOperationalError, OperationalFailureReason
from autojudge.pool import PoolExhaustedError, PoolManager, PoolShutdownError
from autojudge.queue_ops import publish_verdict, refresh_job_progress
from autojudge.repetitions import _run_repeated_test_case
from autojudge.standard_case_attempts import CaseContainer, run_standard_case
from autojudge.testcase_snapshot import TestCaseDataError, TestCaseDomain, TestCaseSnapshot
from autojudge.types import (
    QueuedSubmission,
    QueueEntry,
    SubmissionSource,
)
from autojudge.verdict import CaseResult, aggregate_verdict, worst_resource_usage
from shared.enumerations import Verdict
from shared.language_registry import get_language
from shared.queue_schema import VerdictEvent
from shared.services.scoreboard_cache import invalidate_contest_result_caches

logger = logging.getLogger(__name__)

Valkey_Client = aiovalkey.Valkey


async def load_job_snapshot(db: DatabaseAccess, domain: TestCaseDomain, problem_id: str) -> TestCaseSnapshot:
    """Read a judgment's job-local test cases, right after its attempt is claimed.

    Taken once per dispatch and before compilation, so an edit published while
    the job compiles or runs cannot change the cases it judges. Missing or
    inconsistent test data is a problem asset the judge cannot use; lock waits
    and an unresolved publication arrive as operational failures already.

    Raises:
        JudgeConfigurationError: ``ASSET_UNAVAILABLE`` for missing or
            inconsistent test data.
        JudgeOperationalError: When the snapshot could not be taken in time.
    """
    try:
        return await db.load_test_case_snapshot(domain, problem_id)
    except TestCaseDataError as exc:
        raise JudgeConfigurationError(OperationalFailureReason.ASSET_UNAVAILABLE, str(exc)) from exc


async def process_submission_job(
    submission: QueuedSubmission,
    db: DatabaseAccess,
    valkey: Valkey_Client,
    pool_manager: PoolManager,
    language_registry: dict[str, LanguageConfig],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    worker_id: str,
    attempt_token: str,
    queue_entry: QueueEntry | None = None,
) -> None:
    """
    Execute the full compile → run → publish pipeline for one submission.

    Args:
        submission: Submission payload loaded from the database.
        db: Open worker database accessor.
        valkey: Async Valkey client for verdict publishing.
        pool_manager: Container pool manager.
        language_registry: Active language registry.
        docker_client: Synchronous Docker client.
        executor: ThreadPoolExecutor for Docker SDK calls.
        worker_id: Stable worker identity string.
        attempt_token: Attempt-scoped claim; every write below is fenced on it,
            so an attempt whose judgment was taken over writes nothing.
        queue_entry: How the job reached the queue, recorded in the
            diagnostics history; ``None`` means since its creation.

    Raises:
        JudgmentOwnershipLost: If another attempt claims the judgment mid-run,
            including when renewing its queue ownership between cases.
    """
    judgment_id = submission.judgment_id
    submission_id = submission.submission_id

    await db.set_judgment_dispatched(
        judgment_id,
        worker_id,
        attempt_token,
        contest_start_time=submission.contest_start_time,
        max_requeues=settings.REAPER_MAX_REQUEUE_COUNT,
        stale_after_seconds=settings.REAPER_STALE_THRESHOLD_MINUTES * 60,
    )
    dispatch_id = await db.open_judge_dispatch(
        domain="contest",
        owner_id=judgment_id,
        attempt_token=attempt_token,
        queue_entry=queue_entry or QueueEntry(),
    )

    async def progress() -> None:
        """Persist attempt progress before renewing its disposable queue claim."""
        await db.refresh_judgment_progress(judgment_id, attempt_token)
        await refresh_job_progress(valkey, job_id=judgment_id, lock_token=attempt_token)

    snapshot = await load_job_snapshot(db, "contest", submission.problem_id)
    await db.record_contest_test_data_generation(judgment_id, attempt_token, snapshot.artifact_generation)
    await db.refresh_judgment_progress(judgment_id, attempt_token)

    try:
        language = get_language(language_registry, submission.language_id)
    except KeyError as exc:
        raise JudgeConfigurationError(OperationalFailureReason.MISSING_LANGUAGE, str(exc)) from exc

    try:
        limits = await db.get_problem_limits(submission.problem_id, submission.language_id)
        prepared_validator = await prepare_custom_validator(
            domain="contest",
            judgment_id=judgment_id,
            problem_id=submission.problem_id,
            db=db,
            language_registry=language_registry,
            docker_client=docker_client,
            executor=executor,
            dispatch_state=snapshot.validator,
        )
    except CustomValidatorUnavailableError as exc:
        # The problem itself has no usable validator: staff must fix it, so this is
        # not a failure a retry could cure. Any other error here is operational.
        await db.set_judgment_failed(
            judgment_id,
            f"Custom validator unavailable: {exc}",
            contest_start_time=submission.contest_start_time,
            attempt_token=attempt_token,
        )
        return
    if prepared_validator is not None and (
        not prepared_validator.compile_result.success or prepared_validator.compile_result.artifact_data is None
    ):
        await db.set_judgment_failed(
            judgment_id,
            f"Custom validator compilation failed: {prepared_validator.compile_result.compile_log}",
            contest_start_time=submission.contest_start_time,
            attempt_token=attempt_token,
        )
        return

    await db.refresh_judgment_progress(judgment_id, attempt_token)
    compile_result = await compile_submission(
        SubmissionSource(
            judgment_id=judgment_id,
            submission_id=submission_id,
            source_code=submission.source_code,
        ),
        language,
        docker_client,
        executor,
    )

    await db.refresh_judgment_progress(judgment_id, attempt_token)
    if not compile_result.success:
        VERDICTS_TOTAL.labels(verdict=Verdict.CE.value, language_id=submission.language_id).inc()
        await db.set_judgment_done(
            judgment_id,
            verdict=Verdict.CE,
            autojudge_only=submission.autojudge_only,
            attempt_token=attempt_token,
            contest_start_time=submission.contest_start_time,
            compile_log=compile_result.compile_log,
        )
        if submission.autojudge_only:
            await publish_verdict(
                valkey,
                VerdictEvent(
                    submission_id=submission_id,
                    judgment_id=judgment_id,
                    verdict=Verdict.CE.value,
                    compile_log=compile_result.compile_log,
                    contest_id=submission.contest_id,
                    team_id=submission.team_id,
                    problem_id=submission.problem_id,
                    update_kind="autojudge",
                ),
            )
        await invalidate_contest_result_caches(valkey, submission.contest_id)
        return

    await db.set_judgment_judging(judgment_id, attempt_token, contest_start_time=submission.contest_start_time)

    try:
        interactive_result, _ = await run_custom_validator_submission(
            domain="contest",
            judgment_id=judgment_id,
            problem_id=submission.problem_id,
            contestant_language=language,
            contestant_artifact=compile_result.artifact_data or b"",
            limits=limits,
            test_cases=snapshot.inputs if prepared_validator is not None else [],
            db=db,
            pool_manager=pool_manager,
            language_registry=language_registry,
            docker_client=docker_client,
            executor=executor,
            prepared=prepared_validator,
            user_language_id=submission.language_id,
            attempt_token=attempt_token,
            on_progress=progress,
            dispatch_id=dispatch_id,
        )
    except CustomValidatorUnavailableError as exc:
        await db.set_judgment_failed(
            judgment_id,
            f"Custom validator unavailable: {exc}",
            contest_start_time=submission.contest_start_time,
            attempt_token=attempt_token,
        )
        return
    if interactive_result is not None:
        verdict = interactive_result.classification.verdict
        if verdict is None:
            raise JudgeOperationalError(
                OperationalFailureReason.VALIDATOR_ABNORMAL_EXIT,
                "Custom validator failed twice without a clean exit.",
            )
        await db.set_judgment_done(
            judgment_id,
            verdict=verdict,
            autojudge_only=submission.autojudge_only,
            attempt_token=attempt_token,
            contest_start_time=submission.contest_start_time,
            compile_log=compile_result.compile_log or None,
            max_wall_time_ms=interactive_result.wall_time_ms,
            max_memory_kb=interactive_result.memory_kb,
            min_wall_time_ms=interactive_result.wall_time_ms,
            min_memory_kb=interactive_result.memory_kb,
        )
        VERDICTS_TOTAL.labels(verdict=verdict.value, language_id=submission.language_id).inc()
        if interactive_result.wall_time_ms is not None:
            SUBMISSION_DURATION_SECONDS.labels(language_id=submission.language_id).observe(
                interactive_result.wall_time_ms / 1000
            )
        if submission.autojudge_only:
            await db.create_balloon_task_if_needed(submission, verdict)
            await publish_verdict(
                valkey,
                VerdictEvent(
                    submission_id=submission_id,
                    judgment_id=judgment_id,
                    verdict=verdict.value,
                    judge_time_ms=interactive_result.wall_time_ms,
                    contest_id=submission.contest_id,
                    team_id=submission.team_id,
                    problem_id=submission.problem_id,
                    update_kind="autojudge",
                ),
            )
        await invalidate_contest_result_caches(valkey, submission.contest_id)
        return

    case_container = CaseContainer(pool_manager, submission.language_id)
    try:
        case_container.container_id = await pool_manager.acquire(submission.language_id)
    except PoolExhaustedError as exc:
        raise JudgeOperationalError(OperationalFailureReason.POOL_EXHAUSTED, str(exc)) from exc
    except PoolShutdownError as exc:
        raise JudgeOperationalError(OperationalFailureReason.POOL_SHUTDOWN, str(exc)) from exc
    checker_judge = build_checker_judge(
        prepared_validator,
        limits=limits,
        user_language_id=submission.language_id,
        pool_manager=pool_manager,
        db=db,
        target="contest",
        owner_id=judgment_id,
        attempt_token=attempt_token,
        on_progress=progress,
        docker_client=docker_client,
        executor=executor,
    )

    try:
        case_results: list[CaseResult] = []
        start_judge = time.monotonic()
        await db.mark_dispatch_cases_started(dispatch_id)

        for test_case in snapshot.cases:
            outcome = await run_standard_case(
                ordinal=test_case.ordinal,
                container=case_container,
                run_repetitions=partial(
                    _run_repeated_test_case,
                    language=language,
                    limits=limits,
                    artifact_data=compile_result.artifact_data or b"",
                    input_data=test_case.input_data,
                    # An output checker replaces the comparator: never compare a checker case.
                    expected_output=None if checker_judge is not None else test_case.expected_output,
                    docker_client=docker_client,
                    executor=executor,
                ),
                dispatch_id=dispatch_id,
                record_attempt=partial(
                    db.record_standard_case_attempt, domain="contest", owner_id=judgment_id, attempt_token=attempt_token
                ),
                on_progress=progress,
                log_label="judging submission",
                log_context={
                    "submission_id": submission_id,
                    "judgment_id": judgment_id,
                    "problem_id": submission.problem_id,
                    "language_id": submission.language_id,
                },
            )
            repeated_result = outcome.result
            checked = await check_repeated_case(checker_judge, test_case, repeated_result)
            verdict = case_verdict(repeated_result, checked)

            TEST_CASES_RUN_TOTAL.labels(language_id=submission.language_id).inc()
            await db.insert_test_result(
                judgment_id=judgment_id,
                test_case_id=test_case.test_case_id,
                test_case_ordinal=test_case.ordinal,
                verdict=verdict,
                wall_time_ms=repeated_result.total_wall_time_ms,
                memory_kb=repeated_result.peak_memory_kb,
                exit_code=repeated_result.exit_code,
                exit_signal=repeated_result.exit_signal,
                stdout_excerpt=repeated_result.stdout_excerpt,
                stderr_excerpt=repeated_result.stderr_excerpt,
                attempt_token=attempt_token,
                case_attempt=checked_case_attempt(outcome.attempt, checked),
                internal_failure=verdict is None,
            )
            if verdict is None:
                # Only an output checker's internal failure leaves a run without a verdict.
                await _fail_on_checker(db, submission, attempt_token, dispatch_id, checked)
                return
            case_results.append(
                CaseResult(
                    verdict=verdict,
                    wall_time_ms=repeated_result.total_wall_time_ms,
                    memory_kb=repeated_result.peak_memory_kb,
                    output_bytes=repeated_result.peak_output_bytes,
                    peak_pids=repeated_result.peak_pids,
                    exit_code=repeated_result.exit_code,
                    exit_signal=repeated_result.exit_signal,
                    stdout_excerpt=repeated_result.stdout_excerpt,
                    stderr_excerpt=repeated_result.stderr_excerpt,
                )
            )
            if verdict != Verdict.AC:
                break

        total_judge_ms = int((time.monotonic() - start_judge) * 1000)
        final_verdict = aggregate_verdict(case_results)
        resource_peak = worst_resource_usage(case_results)
        VERDICTS_TOTAL.labels(verdict=final_verdict.value, language_id=submission.language_id).inc()
        SUBMISSION_DURATION_SECONDS.labels(language_id=submission.language_id).observe(total_judge_ms / 1000)

        await db.set_judgment_done(
            judgment_id,
            verdict=final_verdict,
            autojudge_only=submission.autojudge_only,
            attempt_token=attempt_token,
            contest_start_time=submission.contest_start_time,
            compile_log=compile_result.compile_log or None,
            max_wall_time_ms=resource_peak["peak_wall_time_ms"],
            max_memory_kb=resource_peak["peak_memory_kb"],
            min_wall_time_ms=resource_peak["min_wall_time_ms"],
            min_memory_kb=resource_peak["min_memory_kb"],
        )
        if submission.autojudge_only:
            await db.create_balloon_task_if_needed(submission, final_verdict)
            await publish_verdict(
                valkey,
                VerdictEvent(
                    submission_id=submission_id,
                    judgment_id=judgment_id,
                    verdict=final_verdict.value,
                    judge_time_ms=total_judge_ms,
                    contest_id=submission.contest_id,
                    team_id=submission.team_id,
                    problem_id=submission.problem_id,
                    update_kind="autojudge",
                ),
            )
        await invalidate_contest_result_caches(valkey, submission.contest_id)
    except PoolExhaustedError as exc:
        raise JudgeOperationalError(OperationalFailureReason.POOL_EXHAUSTED, str(exc)) from exc
    except PoolShutdownError as exc:
        raise JudgeOperationalError(OperationalFailureReason.POOL_SHUTDOWN, str(exc)) from exc
    finally:
        if case_container.container_id is not None:
            with suppress(Exception):
                await pool_manager.release(case_container.container_id)
        if checker_judge is not None:
            await checker_judge.close()


async def _fail_on_checker(
    db: DatabaseAccess,
    submission: QueuedSubmission,
    attempt_token: str,
    dispatch_id: str,
    checked: CheckedCase | None,
) -> None:
    """End a Contest judgment whose output checker produced no verdict.

    A contract failure (exit 3 or an undocumented code) is a problem defect a
    retry cannot cure: the judgment is ``FAILED``. A checker that crashed twice
    follows the interactive validator in Contest: the bounded retry and operator
    hold, with no verdict and never any containment -- the checker and the
    problem are left untouched. Worker and staging failures are operational.

    Raises:
        JudgeOperationalError: For a crash, a staging failure or a worker fault.
    """
    if checked is None:
        raise RuntimeError("A test case ended without a verdict outside the output checker")
    if checked.failure is CheckerFailure.CONTRACT:
        await db.set_judgment_failed(
            submission.judgment_id,
            checked.failure_message,
            contest_start_time=submission.contest_start_time,
            attempt_token=attempt_token,
        )
        return
    if checked.operational_error is not None:
        raise checked.operational_error
    try:
        await db.note_interactive_validator_failure(dispatch_id)
    except Exception:
        logger.exception("Could not note the checker failure of dispatch %s", dispatch_id)
    raise JudgeOperationalError(OperationalFailureReason.VALIDATOR_ABNORMAL_EXIT, checked.failure_message)
