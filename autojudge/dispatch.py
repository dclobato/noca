#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
Job dispatch.

Routes one dequeued queue job to the correct processing pipeline by its
first-class job kind, owns the idempotency lock, and on failure persists a
terminal FAILED verdict before clearing the job's Valkey state.

Public API
----------
- process_job(...): test/seam entry point — lock + run a web submission
- dispatch_job(...): production entry point — route by JobKind and handle failures
"""

import asyncio
import json
import logging
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial
from typing import Any, cast

import docker

from autojudge.arena_submission_job import process_arena_submission_job
from autojudge.config import settings
from autojudge.custom_validator_validation import process_custom_validator_validation
from autojudge.db import DatabaseAccess, QueuedSubmission
from autojudge.db._judge_diagnostics import DispatchOutcome
from autojudge.languages import LanguageConfig
from autojudge.metrics import JOBS_COMPLETED_TOTAL, JOBS_DISPATCHED_TOTAL
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.operational_metrics import (
    OPERATIONAL_FAILURES_TOTAL,
    OPERATIONAL_HELD_TOTAL,
    OPERATIONAL_RETRIES_TOTAL,
)
from autojudge.pool import PoolManager
from autojudge.profiling_job import process_profiling_job
from autojudge.queue_ops import (
    Valkey_Client,
    cleanup_claimed_job,
    read_queue_entry,
    refresh_job_progress,
    remove_from_inflight,
)
from autojudge.solution_test_job import process_solution_test_job
from autojudge.submission_job import process_submission_job
from autojudge.types import JobIdentityNotFound, JobNotDispatchable, JudgmentOwnershipLost, QueueEntry
from autojudge.worker_cooldown import OperationalCooldown
from shared.queue_schema import JobKind
from shared.services.valkey_service.constants import QUEUE_JUDGE_LOCK_PREFIX

logger = logging.getLogger(__name__)


def _new_lock_token(worker_id: str) -> str:
    """Return an attempt-specific lock token carrying the operator-facing worker id."""
    return f"{worker_id}:{uuid.uuid4().hex}"


async def process_job(
    *,
    submission: QueuedSubmission,
    db: DatabaseAccess,
    valkey: Valkey_Client,
    pool_manager: PoolManager,
    language_registry: dict[str, LanguageConfig],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor | None,
    worker_id: str,
) -> None:
    """
    Acquire the idempotency lock and run one submission through the pipeline.

    This entry point is used directly by tests; production code goes through
    dispatch_job which loads the submission from the DB first.

    Args:
        submission: Loaded submission payload.
        db: Open worker database accessor.
        valkey: Async Valkey client.
        pool_manager: Container pool manager.
        language_registry: Active language registry.
        docker_client: Synchronous Docker client.
        executor: ThreadPoolExecutor for Docker SDK calls (may be None in tests).
        worker_id: Stable worker identity string.
    """
    lock_key = f"{QUEUE_JUDGE_LOCK_PREFIX}:{submission.judgment_id}"
    lock_token = _new_lock_token(worker_id)
    acquired = await valkey.set(lock_key, lock_token, nx=True, ex=settings.LOCK_TTL_SECONDS)
    if not acquired:
        with suppress(Exception):
            await remove_from_inflight(valkey, submission.judgment_id)
        return

    clean_up = True
    history_outcome: DispatchOutcome | None = None
    try:
        await process_submission_job(
            submission=submission,
            db=db,
            valkey=valkey,
            pool_manager=pool_manager,
            language_registry=language_registry,
            docker_client=docker_client,
            executor=executor,  # type: ignore[arg-type]
            worker_id=worker_id,
            attempt_token=lock_token,
        )
        history_outcome = "finished"
    except asyncio.CancelledError:
        clean_up = False  # preserve inflight/lock so the reaper can recover
        raise
    except JudgmentOwnershipLost as exc:
        history_outcome = "ownership_lost"
        logger.warning("Abandoned judgment %s: %s", submission.judgment_id, exc)
    except Exception as exc:
        history_outcome = "error"
        logger.error(f"Unexpected error processing submission {submission.judgment_id}: {str(exc)}")
    finally:
        if history_outcome is not None:
            await _close_dispatch_history(db, lock_token, history_outcome)
        if clean_up:
            try:
                cleanup_outcome = await cleanup_claimed_job(
                    valkey,
                    job_id=submission.judgment_id,
                    lock_token=lock_token,
                )
                if cleanup_outcome == "not_owner":
                    logger.warning(
                        "Skipped cleanup for judgment %s because its lock belongs to another attempt",
                        submission.judgment_id,
                    )
            except Exception as exc:
                logger.error("Failed to clean up judgment %s: %s", submission.judgment_id, exc)


async def _close_dispatch_history(db: DatabaseAccess, lock_token: str, outcome: DispatchOutcome) -> None:
    """Close this attempt's recorded dispatch, if it opened one, after the job ended.

    Runs after the owner's terminal write, so a dispatch only reads
    ``completed`` once its verdict is persisted. A diagnostics write never
    changes the job's outcome or its queue cleanup.
    """
    try:
        await db.close_judge_dispatch(lock_token, outcome)
    except Exception:
        logger.exception("Could not close the recorded dispatch of attempt %s", lock_token)


async def _persist_job_failure(
    db: DatabaseAccess,
    job_id: str,
    job_kind: str,
    exc: Exception,
    attempt_token: str,
) -> tuple[bool, str]:
    """Persist a terminal FAILED verdict for a profiling or solution-test job whose processing raised.

    Selects the right ``db.set_*_failed`` accessor by job kind. Judgments (Web and
    Arena) are never failed here: they have a durable attempt budget and are
    recorded by ``_record_operational_failure`` instead. On persistence failure it
    logs the shared diagnostic JSON shape and reports that cleanup must not proceed.

    Args:
        db: Open worker database accessor.
        job_id: Job identifier.
        job_kind: JobKind string for the dequeued job.
        exc: The exception raised while processing the job.
        attempt_token: This attempt's claim, so a judgment another attempt has
            taken over is left for that attempt to finish.

    Returns:
        ``(persisted, metric_job_kind)`` — whether the verdict was stored and the
        job kind that should label the completion metric.
    """
    metric_job_kind = job_kind
    try:
        if job_kind == JobKind.CUSTOM_VALIDATOR_VALIDATION:
            return False, metric_job_kind

        if job_kind == JobKind.PROFILING:
            await db.set_profiling_failed(job_id, f"Internal judge error: {exc}", attempt_token=attempt_token)
        elif job_kind == JobKind.SOLUTION_TEST:
            await db.set_solution_test_failed(
                job_id,
                f"Internal judge error: {exc}\n\n{traceback.format_exc()}",
                attempt_token=attempt_token,
            )
        elif job_kind in (JobKind.ARENA_SUBMISSION, JobKind.SUBMISSION):
            # A judgment is never failed for an exception that is not the judge's verdict. An Arena
            # judgment, or a Web one that failed after its claim, is recorded for retry or hold by
            # ``_record_operational_failure``. One that failed before the claim (the submission could
            # not even be loaded) has nothing to record and spent no attempt: its queue state is
            # kept, so the reaper requeues it once the cause clears.
            return False, metric_job_kind
    except Exception as persist_exc:
        logger.error(
            json.dumps(
                {"job_id": job_id, "error": str(exc), "persist_error": str(persist_exc)},
                indent=2,
            )
        )
        return False, metric_job_kind
    return True, metric_job_kind


async def _record_operational_failure(
    *,
    db: DatabaseAccess,
    job_id: str,
    recovery_kind: str,
    attempt_token: str,
    failure: JudgeOperationalError,
) -> bool:
    """Record durable recovery state and report whether queue state may be cleaned.

    Serves the two judgment kinds with a durable attempt budget: Arena and Web
    submissions. A failed recovery write is deliberately treated as retryable.
    The current Valkey claim remains inflight so the reaper can recover it after
    PostgreSQL returns; a database write is never a prerequisite for retaining
    the job. A judgment this attempt no longer owns is left to its new owner.
    """
    reason = failure.reason.value
    OPERATIONAL_FAILURES_TOTAL.labels(job_kind=recovery_kind, reason=reason).inc()
    record = (
        db.record_arena_operational_failure
        if recovery_kind == JobKind.ARENA_SUBMISSION
        else db.record_operational_failure
    )
    try:
        outcome = await record(
            job_id,
            attempt_token=attempt_token,
            reason=reason,
            max_requeues=settings.REAPER_MAX_REQUEUE_COUNT,
            retry_delay_seconds=settings.REAPER_STALE_THRESHOLD_MINUTES * 60,
        )
    except JudgmentOwnershipLost:
        raise
    except Exception:
        logger.exception(
            "Could not persist operational recovery state; preserving queue ownership",
            extra={"job_id": job_id, "job_kind": recovery_kind, "reason": reason},
        )
        return False

    if outcome == "held":
        OPERATIONAL_HELD_TOTAL.labels(reason=reason).inc()
        return True
    OPERATIONAL_RETRIES_TOTAL.labels(reason=reason).inc()
    return False


async def dispatch_job(
    *,
    job_id: str,
    job_kind: str,
    db: DatabaseAccess,
    valkey: Valkey_Client,
    pool_manager: PoolManager,
    language_registry: dict[str, LanguageConfig],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    wid: str,
    operational_cooldown: OperationalCooldown | None = None,
) -> None:
    """
    Dispatch one queued worker job by its first-class job kind.

    Args:
        job_id: Job identifier (judgment_id, profiling_run_id, or solution_test_run_id).
        job_kind: JobKind string determining which pipeline to invoke.
        db: Open worker database accessor.
        valkey: Async Valkey client.
        pool_manager: Container pool manager.
        language_registry: Active language registry.
        docker_client: Synchronous Docker client.
        executor: ThreadPoolExecutor for Docker SDK calls.
        wid: Stable worker identity string.
    """
    lock_key = f"{QUEUE_JUDGE_LOCK_PREFIX}:{job_id}"
    lock_token = _new_lock_token(wid)
    acquired = await valkey.set(lock_key, lock_token, nx=True, ex=settings.LOCK_TTL_SECONDS)
    if not acquired:
        await remove_from_inflight(valkey, job_id)
        JOBS_COMPLETED_TOTAL.labels(job_kind=job_kind, outcome="lock_miss").inc()
        return

    JOBS_DISPATCHED_TOTAL.labels(job_kind=job_kind).inc()
    # Submissions and solution tests record a diagnostics history keyed by
    # this attempt's token, in both judge modes.
    records_history = job_kind not in (JobKind.CUSTOM_VALIDATOR_VALIDATION, JobKind.PROFILING)
    queue_entry = await read_queue_entry(valkey, job_id) if records_history else QueueEntry()
    history_outcome: DispatchOutcome | None = None
    cleanup_job_state = False
    metric_job_kind = job_kind
    recovery_kind: str | None = JobKind.ARENA_SUBMISSION if job_kind == JobKind.ARENA_SUBMISSION else None

    try:
        if job_kind == JobKind.CUSTOM_VALIDATOR_VALIDATION:
            job_hash_result = valkey.hgetall(f"judge:job:{job_id}")
            job_hash = cast(
                dict[Any, Any],
                await job_hash_result if asyncio.iscoroutine(job_hash_result) else job_hash_result,
            )
            decoded = {
                (key.decode() if isinstance(key, bytes) else str(key)): (
                    value.decode() if isinstance(value, bytes) else str(value)
                )
                for key, value in job_hash.items()
            }
            await process_custom_validator_validation(
                validation_id=job_id,
                domain=decoded["domain"],
                problem_id=decoded["problem_id"],
                candidate_token=decoded["candidate_token"],
                connection=db.connection,
                language_registry=language_registry,
                docker_client=docker_client,
                executor=executor,
            )
            cleanup_job_state = True
            if operational_cooldown is not None:
                operational_cooldown.note_success()
            JOBS_COMPLETED_TOTAL.labels(job_kind=job_kind, outcome="done").inc()
            return

        if job_kind == JobKind.PROFILING:
            profiling_run = await db.get_profiling_run_for_judging(job_id)
            await process_profiling_job(
                profiling_run=profiling_run,
                db=db,
                pool_manager=pool_manager,
                language_registry=language_registry,
                docker_client=docker_client,
                executor=executor,
                worker_id=wid,
                attempt_token=lock_token,
            )
            cleanup_job_state = True
            if operational_cooldown is not None:
                operational_cooldown.note_success()
            JOBS_COMPLETED_TOTAL.labels(job_kind=job_kind, outcome="done").inc()
            return

        if job_kind == JobKind.SOLUTION_TEST:
            solution_test_run = await db.get_solution_test_run_for_judging(job_id)
            await process_solution_test_job(
                solution_test_run=solution_test_run,
                db=db,
                pool_manager=pool_manager,
                language_registry=language_registry,
                docker_client=docker_client,
                executor=executor,
                worker_id=wid,
                attempt_token=lock_token,
                on_progress=partial(refresh_job_progress, valkey, job_id=job_id, lock_token=lock_token),
                queue_entry=queue_entry,
            )
            cleanup_job_state = True
            if operational_cooldown is not None:
                operational_cooldown.note_success()
            history_outcome = "finished"
            JOBS_COMPLETED_TOTAL.labels(job_kind=job_kind, outcome="done").inc()
            return

        if job_kind == JobKind.ARENA_SUBMISSION:
            try:
                arena_submission = await db.get_arena_submission_for_judging(job_id)
            except LookupError as exc:
                raise JobIdentityNotFound(str(exc)) from exc
            await process_arena_submission_job(
                submission=arena_submission,
                db=db,
                valkey=valkey,
                pool_manager=pool_manager,
                language_registry=language_registry,
                docker_client=docker_client,
                executor=executor,
                worker_id=wid,
                attempt_token=lock_token,
                queue_entry=queue_entry,
            )
            cleanup_job_state = True
            if operational_cooldown is not None:
                operational_cooldown.note_success()
            history_outcome = "finished"
            JOBS_COMPLETED_TOTAL.labels(job_kind=job_kind, outcome="done").inc()
            return

        try:
            submission = await db.get_submission_for_judging(job_id)
        except JobNotDispatchable:
            raise
        except LookupError as submission_exc:
            recovery_kind = JobKind.ARENA_SUBMISSION
            try:
                arena_submission = await db.get_arena_submission_for_judging(job_id)
            except LookupError as exc:
                raise JobIdentityNotFound(str(exc)) from exc
            metric_job_kind = JobKind.ARENA_SUBMISSION
            logger.warning(
                f"Dequeued job {job_id} resolved as Arena submission after legacy submission lookup failed: "
                f"{str(submission_exc)}"
            )
            await process_arena_submission_job(
                submission=arena_submission,
                db=db,
                valkey=valkey,
                pool_manager=pool_manager,
                language_registry=language_registry,
                docker_client=docker_client,
                executor=executor,
                worker_id=wid,
                attempt_token=lock_token,
                queue_entry=queue_entry,
            )
        else:
            recovery_kind = JobKind.SUBMISSION
            await process_submission_job(
                submission=submission,
                db=db,
                valkey=valkey,
                pool_manager=pool_manager,
                language_registry=language_registry,
                docker_client=docker_client,
                executor=executor,
                worker_id=wid,
                attempt_token=lock_token,
                queue_entry=queue_entry,
            )
        cleanup_job_state = True
        if operational_cooldown is not None:
            operational_cooldown.note_success()
        history_outcome = "finished"
        JOBS_COMPLETED_TOTAL.labels(job_kind=metric_job_kind, outcome="done").inc()
    except (JobIdentityNotFound, JobNotDispatchable) as exc:
        logger.warning(f"Dequeued job {job_id} cannot be processed: {str(exc)}")
        cleanup_job_state = True
        JOBS_COMPLETED_TOTAL.labels(job_kind=metric_job_kind, outcome="lookup_error").inc()
    except JudgmentOwnershipLost as exc:
        history_outcome = "ownership_lost"
        # Another attempt owns the judgment now and will finish it. This attempt
        # must not persist a verdict, a failure, or clean up queue state that
        # belongs to the new owner.
        logger.warning("Abandoned job %s: %s", job_id, exc)
        JOBS_COMPLETED_TOTAL.labels(job_kind=metric_job_kind, outcome="ownership_lost").inc()
    except asyncio.CancelledError:
        logger.warning("Job processing cancelled; preserving inflight metadata for reaper recovery")
        logger.warning(json.dumps({"job_id": job_id, "job_kind": job_kind}, indent=2))
        raise
    except JudgeOperationalError as exc:
        history_outcome = "error"
        if operational_cooldown is not None:
            operational_cooldown.note_failure()
        logger.exception(
            "Judge operational failure",
            extra={"job_id": job_id, "job_kind": metric_job_kind, "worker_id": wid, "reason": exc.reason.value},
        )
        if recovery_kind is not None:
            cleanup_job_state = await _record_operational_failure(
                db=db,
                job_id=job_id,
                recovery_kind=recovery_kind,
                attempt_token=lock_token,
                failure=exc,
            )
            if cleanup_job_state:
                JOBS_COMPLETED_TOTAL.labels(job_kind=metric_job_kind, outcome="held").inc()
        else:
            cleanup_job_state, metric_job_kind = await _persist_job_failure(db, job_id, job_kind, exc, lock_token)
            if cleanup_job_state:
                JOBS_COMPLETED_TOTAL.labels(job_kind=metric_job_kind, outcome="failed").inc()
    except Exception as exc:
        history_outcome = "error"
        if recovery_kind is not None:
            if operational_cooldown is not None:
                operational_cooldown.note_failure()
            failure = JudgeOperationalError(OperationalFailureReason.UNEXPECTED, str(exc))
            logger.exception(
                "Unexpected judge operational failure",
                extra={"job_id": job_id, "job_kind": metric_job_kind, "worker_id": wid},
            )
            cleanup_job_state = await _record_operational_failure(
                db=db,
                job_id=job_id,
                recovery_kind=recovery_kind,
                attempt_token=lock_token,
                failure=failure,
            )
            if cleanup_job_state:
                JOBS_COMPLETED_TOTAL.labels(job_kind=metric_job_kind, outcome="held").inc()
        else:
            logger.error(f"Unexpected error processing job {job_id}: {str(exc)}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            cleanup_job_state, metric_job_kind = await _persist_job_failure(db, job_id, job_kind, exc, lock_token)
            if cleanup_job_state:
                JOBS_COMPLETED_TOTAL.labels(job_kind=metric_job_kind, outcome="failed").inc()
    finally:
        if records_history and history_outcome is not None:
            await _close_dispatch_history(db, lock_token, history_outcome)
        if cleanup_job_state:
            try:
                cleanup_outcome = await cleanup_claimed_job(
                    valkey,
                    job_id=job_id,
                    lock_token=lock_token,
                )
                if cleanup_outcome == "not_owner":
                    logger.warning(
                        "Skipped cleanup for job %s because its lock belongs to another attempt",
                        job_id,
                    )
            except Exception as exc:
                logger.error("Failed to clean up job %s: %s", job_id, exc)
