#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena submission job processing pipeline."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial

import docker
import valkey.asyncio as aiovalkey

from autojudge.checker_case import CheckedCase, CheckerFailure, PreparedOutputChecker
from autojudge.checker_wiring import build_checker_judge, case_verdict, check_repeated_case, checked_case_attempt
from autojudge.compiler import compile_submission
from autojudge.custom_validator_submission import (
    CustomValidatorUnavailableError,
    prepare_custom_validator,
    run_custom_validator_submission,
)
from autojudge.db import DatabaseAccess, QueuedArenaSubmission
from autojudge.metrics import SUBMISSION_DURATION_SECONDS, TEST_CASES_RUN_TOTAL, VERDICTS_TOTAL
from autojudge.operational import JudgeConfigurationError, JudgeOperationalError, OperationalFailureReason
from autojudge.pool import PoolExhaustedError, PoolManager, PoolShutdownError
from autojudge.queue_ops import publish_arena_verdict, refresh_job_progress
from autojudge.repetitions import _run_repeated_test_case
from autojudge.standard_case_attempts import CaseContainer, run_standard_case
from autojudge.submission_job import load_job_snapshot
from autojudge.types import QueueEntry, SubmissionSource
from autojudge.verdict import CaseResult, aggregate_verdict, worst_resource_usage
from shared.enumerations import Verdict
from shared.language_registry import LanguageConfig, get_language
from shared.queue_schema import ArenaVerdictEvent
from shared.services.valkey_service.constants import (
    QUEUE_INFLIGHT_KEY,
    QUEUE_INFLIGHT_TIMES_KEY,
    QUEUE_JOB_HASH_PREFIX,
    QUEUE_JUDGE_LOCK_PREFIX,
    QUEUE_PENDING_KEY,
    QUEUE_PRIORITY_KEY,
)

logger = logging.getLogger(__name__)

Valkey_Client = aiovalkey.Valkey


async def _remove_contained_jobs(valkey: Valkey_Client, judgment_ids: list[str]) -> None:
    """Best-effort removal of judgments terminalized by problem containment."""
    for judgment_id in judgment_ids:
        with suppress(Exception):
            pipe = valkey.pipeline()
            pipe.lrem(QUEUE_PENDING_KEY, 0, judgment_id)
            pipe.lrem(QUEUE_PRIORITY_KEY, 0, judgment_id)
            pipe.lrem(QUEUE_INFLIGHT_KEY, 0, judgment_id)
            pipe.delete(f"{QUEUE_JOB_HASH_PREFIX}:{judgment_id}")
            pipe.delete(f"{QUEUE_JUDGE_LOCK_PREFIX}:{judgment_id}")
            pipe.zrem(QUEUE_INFLIGHT_TIMES_KEY, judgment_id)
            await pipe.execute()


async def process_arena_submission_job(
    *,
    submission: QueuedArenaSubmission,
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
    """Execute compile, fail-fast tests, and Arena-specific persistence.

    Every write below is fenced on ``attempt_token``, the claim stamped by this
    attempt's dispatch, so an attempt whose judgment was taken over by a reaper
    requeue writes nothing. ``queue_entry`` tells how the job reached the queue,
    for the diagnostics history; ``None`` means since its creation.

    Raises:
        JudgmentOwnershipLost: If another attempt claims the judgment mid-run,
            including when renewing its queue ownership between cases.
    """
    judgment_id = submission.judgment_id
    submission_id = submission.submission_id

    async def _publish(verdict: Verdict) -> None:
        """Publish the finalized Arena verdict for the live feed (best-effort)."""
        await publish_arena_verdict(
            valkey,
            ArenaVerdictEvent(
                submission_id=submission_id,
                judgment_id=judgment_id,
                verdict=verdict.value,
            ),
        )

    await db.set_arena_judgment_dispatched(judgment_id, worker_id, attempt_token)
    dispatch_id = await db.open_judge_dispatch(
        domain="arena",
        owner_id=judgment_id,
        attempt_token=attempt_token,
        queue_entry=queue_entry or QueueEntry(),
    )
    progress = partial(refresh_job_progress, valkey, job_id=judgment_id, lock_token=attempt_token)
    snapshot = await load_job_snapshot(db, "arena", submission.problem_id)
    await db.record_arena_test_data_generation(judgment_id, attempt_token, snapshot.artifact_generation)
    try:
        language = get_language(language_registry, submission.language_id)
    except KeyError as exc:
        raise JudgeConfigurationError(OperationalFailureReason.MISSING_LANGUAGE, str(exc)) from exc

    try:
        prepared_validator = await prepare_custom_validator(
            domain="arena",
            judgment_id=judgment_id,
            problem_id=submission.problem_id,
            db=db,
            language_registry=language_registry,
            docker_client=docker_client,
            executor=executor,
        )
    except CustomValidatorUnavailableError:
        await db.set_arena_judgment_failed(
            judgment_id,
            "Problem temporarily unavailable. An administrator must repair its validator.",
            attempt_token,
        )
        return
    if prepared_validator is not None and (
        not prepared_validator.compile_result.success or prepared_validator.compile_result.artifact_data is None
    ):
        # The active revision compiled when it was validated, so the same source
        # failing now points at this worker's image, toolchain, or resources --
        # never proof that the problem is broken everywhere.
        raise JudgeOperationalError(
            OperationalFailureReason.VALIDATOR_COMPILE,
            f"Active custom validator of Arena problem '{submission.problem_id}' failed to compile on this worker "
            f"(exit {prepared_validator.compile_result.exit_code}): {prepared_validator.compile_result.compile_log}",
        )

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
    if not compile_result.success:
        await db.set_arena_judgment_done(
            submission,
            verdict=Verdict.CE,
            attempt_token=attempt_token,
            compile_log=compile_result.compile_log,
        )
        VERDICTS_TOTAL.labels(verdict=Verdict.CE.value, language_id=submission.language_id).inc()
        await _publish(Verdict.CE)
        return

    await db.set_arena_judgment_judging(judgment_id, attempt_token)
    interactive_result, _ = await run_custom_validator_submission(
        domain="arena",
        judgment_id=judgment_id,
        problem_id=submission.problem_id,
        contestant_language=language,
        contestant_artifact=compile_result.artifact_data or b"",
        limits=submission.limits,
        test_cases=snapshot.inputs,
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
    if interactive_result is not None:
        verdict = interactive_result.classification.verdict
        if verdict is None:
            # Local causes were already raised as operational failures, so a
            # verdictless result here is attributable to the validator itself.
            queued_ids = await db.contain_arena_validator_crash(
                submission.problem_id,
                judgment_id,
                attempt_token=attempt_token,
                validator_language_id=prepared_validator.language.id if prepared_validator is not None else None,
                validator_source=prepared_validator.source_code if prepared_validator is not None else None,
            )
            await _remove_contained_jobs(valkey, queued_ids)
            return
        await db.set_arena_judgment_done(
            submission,
            verdict=verdict,
            attempt_token=attempt_token,
            compile_log=compile_result.compile_log or None,
            max_wall_time_ms=interactive_result.wall_time_ms,
            max_memory_kb=interactive_result.memory_kb,
            max_output_bytes=interactive_result.contestant_output_bytes,
        )
        VERDICTS_TOTAL.labels(verdict=verdict.value, language_id=submission.language_id).inc()
        if interactive_result.wall_time_ms is not None:
            SUBMISSION_DURATION_SECONDS.labels(language_id=submission.language_id).observe(
                interactive_result.wall_time_ms / 1000
            )
        await _publish(verdict)
        return

    case_container = CaseContainer(pool_manager, submission.language_id)
    try:
        case_container.container_id = await pool_manager.acquire(submission.language_id)
    except PoolExhaustedError as exc:
        raise JudgeOperationalError(OperationalFailureReason.POOL_EXHAUSTED, str(exc)) from exc
    except PoolShutdownError as exc:
        raise JudgeOperationalError(OperationalFailureReason.POOL_SHUTDOWN, str(exc)) from exc

    record_attempt = partial(
        db.record_standard_case_attempt, domain="arena", owner_id=judgment_id, attempt_token=attempt_token
    )
    checker_judge = build_checker_judge(
        prepared_validator,
        limits=submission.limits,
        user_language_id=submission.language_id,
        pool_manager=pool_manager,
        db=db,
        target="arena",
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
                    limits=submission.limits,
                    artifact_data=compile_result.artifact_data or b"",
                    input_data=test_case.input_data,
                    # An output checker replaces the comparator: never compare a checker case.
                    expected_output=None if checker_judge is not None else test_case.expected_output,
                    docker_client=docker_client,
                    executor=executor,
                ),
                dispatch_id=dispatch_id,
                record_attempt=record_attempt,
                on_progress=progress,
                log_label="judging Arena submission",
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
            case_attempt = checked_case_attempt(outcome.attempt, checked)

            TEST_CASES_RUN_TOTAL.labels(language_id=submission.language_id).inc()
            # A standard judgment stores only its stopping case; an output-checker
            # judgment stores every executed case, as its contract requires.
            if verdict != Verdict.AC or checker_judge is not None:
                await db.insert_arena_test_result(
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
                    case_attempt=case_attempt,
                    internal_failure=verdict is None,
                )
            elif case_attempt is not None:
                # An AC case without a result row writes its diagnostics row alone,
                # fenced on the claim.
                await record_attempt(case_attempt)
            if verdict is None:
                # Only an output checker's internal failure leaves a run without a verdict.
                await _fail_on_checker(db, valkey, submission, attempt_token, prepared_validator, checked)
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
        await db.set_arena_judgment_done(
            submission,
            verdict=final_verdict,
            attempt_token=attempt_token,
            compile_log=compile_result.compile_log or None,
            max_wall_time_ms=resource_peak["peak_wall_time_ms"],
            max_memory_kb=resource_peak["peak_memory_kb"],
            max_output_bytes=resource_peak["peak_output_bytes"],
        )
        VERDICTS_TOTAL.labels(verdict=final_verdict.value, language_id=submission.language_id).inc()
        SUBMISSION_DURATION_SECONDS.labels(language_id=submission.language_id).observe(total_judge_ms / 1000)
        await _publish(final_verdict)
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
    valkey: Valkey_Client,
    submission: QueuedArenaSubmission,
    attempt_token: str,
    prepared: object,
    checked: CheckedCase | None,
) -> None:
    """End an Arena judgment whose output checker produced no verdict.

    A contract failure is a problem defect a retry cannot cure: the judgment is
    ``FAILED``, and the checker and the problem are left untouched. A checker
    that crashed twice by its own fault is contained exactly like an interactive
    validator: its revision becomes ``RUNTIME_FAILED``, the problem is disabled,
    this and the problem's queued judgments are held, and the owner and admins
    are notified. Worker and staging failures are operational.

    Raises:
        JudgeOperationalError: For a staging failure or a worker fault.
    """
    if checked is None or not isinstance(prepared, PreparedOutputChecker):
        raise RuntimeError("A test case ended without a verdict outside the output checker")
    if checked.failure is CheckerFailure.CONTRACT:
        await db.set_arena_judgment_failed(submission.judgment_id, checked.failure_message, attempt_token)
        return
    if checked.operational_error is not None:
        raise checked.operational_error
    queued_ids = await db.contain_arena_validator_crash(
        submission.problem_id,
        submission.judgment_id,
        attempt_token=attempt_token,
        validator_language_id=prepared.language.id,
        validator_source=prepared.source_code,
    )
    await _remove_contained_jobs(valkey, queued_ids)
