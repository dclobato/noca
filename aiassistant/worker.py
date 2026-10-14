#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""AI Assistant worker process.

Single-worker process that dequeues Arena AI review jobs from
``ai:queue:pending``, calls the OpenAI Responses API, and writes the result
back to ``arena_submissions``.

Entry point: ``main`` (console script ``noca-aiassistant``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from secrets_manager import SecretsConfig, SecretsManager

from aiassistant.batch_flusher import run_batch_flusher_loop
from aiassistant.batch_poller import run_batch_poller_loop
from aiassistant.config import settings
from aiassistant.database import create_engine
from aiassistant.db.batch_queries import (
    delete_batch_job,
    get_batch_job_for_submission,
    insert_staged_batch_job,
)
from aiassistant.db.interactive_queries import InteractiveContext, get_interactive_context
from aiassistant.db.queries import (
    ProblemData,
    get_problem_data,
    get_submission_for_review,
    get_user_api_key,
    get_user_prefered_language,
)
from aiassistant.db.request_queries import ReviewRequestRow, begin_processing_attempt, get_request, resolve_request
from aiassistant.interactive_context import build_interactive_note
from aiassistant.reaper import run_reaper_loop
from aiassistant.reconciler import run_reconciler_loop
from aiassistant.request_lifecycle import (
    TERMINAL_OPENAI_ERRORS,
    FailureNotice,
    complete_request,
    fail_request,
)
from aiassistant.reviewer import ReviewResult, call_ai_review
from shared.app_logging import configure_logging, log_settings
from shared.db_schema.custom_types import init_encrypted_string
from shared.enumerations import ARENA_AI_BATCH_JOB_TERMINAL_STATUSES, Environment
from shared.services.arena_account_lifecycle import lock_arena_submission
from shared.services.startup_wait import wait_for_db, wait_for_valkey
from shared.services.valkey_service import (
    LivePauseFlag,
    ValkeyRuntime,
    WorkerClass,
    WorkerCommandType,
    mark_worker_offline,
    prune_all_stale_workers,
    publish_worker_last_job,
    reconcile_worker_pause_state,
    resolve_worker_id,
    worker_command_loop,
    worker_presence_loop,
)
from shared.services.valkey_service.queue_ops import (
    complete_arena_ai_review_job,
    dequeue_arena_ai_review_job_id,
    get_ai_review_job_hash,
)
from shared.services.worker_heartbeat import heartbeat_loop, remove_heartbeat, touch_heartbeat

try:
    APP_VERSION = version("noca-aiassistant")
except PackageNotFoundError:
    APP_VERSION = "dev"

logger = logging.getLogger(__name__)


def _prefered_language_instruction(prefered_language: str) -> str:
    """Return the task-content instruction for the user's preferred locale."""
    display_name = {
        "en-US": "English (United States)",
        "pt-BR": "Brazilian Portuguese",
    }.get(prefered_language, "English (United States)")
    return f"Respond in the user's preferred language: {display_name} ({prefered_language})."


# Classification of OpenAI failures: see docs/AIREVIEW_FLOW.md (4.1) and
# aiassistant.request_lifecycle.TERMINAL_OPENAI_ERRORS.
_TERMINAL_OPENAI_ERRORS = TERMINAL_OPENAI_ERRORS


def _max_attempts() -> int:
    """Total attempts a request may take: the first one plus the configured retries."""
    return 1 + settings.AI_MAX_REQUEUE_COUNT


async def _process_job(
    submission_id: str,
    engine: object,
    valkey_runtime: ValkeyRuntime,
    use_platform_key: bool | None = None,
    request_id: str | None = None,
) -> None:
    """Fetch job data, call OpenAI, store result, and clean up Valkey state.

    The request row in ``arena_ai_review_requests`` decides the delivery mode and
    the key origin; the job hash only locates it. A job without ``request_id`` is
    a legacy one and is adopted into a request under the submission lock.

    Includes idempotency guards: a submission that already has a review, or a
    request already terminal, is cleaned up without a second API call.

    Args:
        submission_id: UUID of the arena_submissions record to review.
        engine: Async SQLAlchemy engine for database access.
        valkey_runtime: Connected Valkey runtime for terminal job cleanup.
        use_platform_key: Legacy hint frozen in a pre-request job hash; ``None``
            when absent. Only used to adopt a legacy job.
        request_id: UUID of the review request this job belongs to, or ``None``
            for a legacy job.
    """
    from sqlalchemy.ext.asyncio import AsyncEngine

    db_engine: AsyncEngine = engine  # type: ignore[assignment]
    queue_id = request_id or submission_id

    # ---- 1. Fetch submission (idempotency checks) ----
    async with db_engine.begin() as conn:
        sub = await get_submission_for_review(conn, submission_id)

    if sub is None and request_id is None:
        # The item may be a request id whose job hash was lost.
        async with db_engine.connect() as conn:
            lost_hash_request = await get_request(conn, submission_id)
        if lost_hash_request is not None:
            await _process_job(
                lost_hash_request.submission_id,
                engine,
                valkey_runtime,
                use_platform_key=use_platform_key,
                request_id=lost_hash_request.id,
            )
            return

    if sub is None:
        logger.warning("Submission %s not found in DB; cleaning up Valkey job", submission_id)
        await complete_arena_ai_review_job(valkey_runtime, queue_id)
        return

    if sub.already_reviewed:
        logger.info(
            "Submission %s already has an AI review row; cleaning up Valkey job",
            submission_id,
        )
        await complete_arena_ai_review_job(valkey_runtime, queue_id)
        return

    # ---- 2. Resolve the request (adopting a legacy job) and count the attempt ----
    async with db_engine.begin() as conn:
        if not await lock_arena_submission(conn, submission_id):
            await complete_arena_ai_review_job(valkey_runtime, queue_id)
            return
        request = await resolve_request(conn, submission_id, request_id=request_id, use_platform_key=use_platform_key)

    if request is None or not request.is_pending:
        logger.info(
            "Submission %s has no pending review request for job %s; discarding",
            submission_id,
            queue_id,
        )
        await complete_arena_ai_review_job(valkey_runtime, queue_id)
        return
    # A legacy job keeps its submission-id queue item and hash until it ends; the
    # adopted request only ever has that one Valkey presence.

    # Batch idempotency guard. A *non-terminal* batch row (including 'staged')
    # means a previous dispatch is genuinely still pending or in flight: skip
    # without creating a duplicate staged row.
    #
    # A *terminal* batch row (failed/expired/cancelled, or completed without a
    # stored review — the already_reviewed check above proves none exists) is a
    # spent attempt. Delete the stale row so a fresh stage can be inserted below.
    async with db_engine.connect() as conn:
        existing_batch = await get_batch_job_for_submission(conn, submission_id)
    if existing_batch is not None:
        if existing_batch.local_status not in ARENA_AI_BATCH_JOB_TERMINAL_STATUSES:
            logger.info(
                "Submission %s has an in-flight batch job %s (status=%s); cleaning up Valkey job",
                submission_id,
                existing_batch.openai_batch_id,
                existing_batch.local_status,
            )
            await complete_arena_ai_review_job(valkey_runtime, queue_id)
            return
        logger.info(
            "Submission %s has a spent terminal batch job %s (status=%s); deleting it to allow re-review",
            submission_id,
            existing_batch.openai_batch_id,
            existing_batch.local_status,
        )
        async with db_engine.begin() as conn:
            await delete_batch_job(conn, submission_id)

    # ---- 3. Resolve API key from the frozen key origin ----
    api_key: str | None
    async with db_engine.begin() as conn:
        api_key = settings.OPENAI_API_KEY if request.uses_platform_key else await get_user_api_key(conn, sub.user_id)
        prefered_language = await get_user_prefered_language(conn, sub.user_id)
        problem: ProblemData = await get_problem_data(conn, sub.problem_id)

    if api_key is None:
        if request.uses_platform_key:
            logger.error(
                "Platform API key not configured for submission %s (user=%s); "
                "set NOCA_AI_OPENAI_API_KEY — failing request %s with refund",
                submission_id,
                sub.user_id,
                request.id,
            )
            await _fail_request_terminal(
                db_engine, valkey_runtime, request, "platform key not configured", FailureNotice.PLATFORM, queue_id
            )
        else:
            logger.error(
                "User API key was removed after request %s was created for submission %s (user=%s); "
                "failing without retry",
                request.id,
                submission_id,
                sub.user_id,
            )
            await _fail_request_terminal(
                db_engine, valkey_runtime, request, "personal key removed", FailureNotice.USER_KEY, queue_id
            )
        return

    # ---- 4. Durable attempt budget ----
    async with db_engine.begin() as conn:
        attempt = await begin_processing_attempt(conn, request.id, _max_attempts())
    if attempt is None:
        logger.error(
            "Request %s exhausted its %d processing attempt(s); failing with refund",
            request.id,
            _max_attempts(),
        )
        await _fail_request_terminal(
            db_engine, valkey_runtime, request, "processing attempts exhausted", _notice_for(request), queue_id
        )
        return

    # ---- 5. Dispatch: platform + batch → staged (windowed); everything else → synchronous ----
    if request.uses_platform_key and not request.is_online:
        await _process_job_batch(
            submission_id,
            db_engine,
            valkey_runtime,
            request_id=request.id,
            queue_id=queue_id,
        )
        return

    async with db_engine.connect() as conn:
        interactive_ctx = await get_interactive_context(conn, submission_id)
    try:
        await _process_job_online(
            submission_id,
            api_key,
            sub,
            problem,
            db_engine,
            valkey_runtime,
            prefered_language,
            interactive_ctx,
            request=request,
            queue_id=queue_id,
        )
    except _TERMINAL_OPENAI_ERRORS as exc:
        logger.error(
            "OpenAI rejected request %s for submission %s (%s): %s — failing without retry",
            request.id,
            submission_id,
            "platform key" if request.uses_platform_key else "user key",
            exc,
        )
        await _fail_request_terminal(
            db_engine, valkey_runtime, request, f"openai: {type(exc).__name__}", _notice_for(request), queue_id
        )
    except Exception as exc:
        if attempt >= _max_attempts():
            logger.exception("Request %s failed on its last attempt (%d)", request.id, attempt)
            await _fail_request_terminal(
                db_engine, valkey_runtime, request, f"openai: {type(exc).__name__}", _notice_for(request), queue_id
            )
            return
        raise


def _notice_for(request: ReviewRequestRow) -> FailureNotice:
    """Pick the failure notification matching the request's key origin."""
    return FailureNotice.PLATFORM if request.uses_platform_key else FailureNotice.USER_KEY


async def _fail_request_terminal(
    db_engine: object,
    valkey_runtime: ValkeyRuntime,
    request: ReviewRequestRow,
    reason: str,
    notice: FailureNotice,
    queue_id: str,
) -> None:
    """End ``request`` in failure through the single terminal transition and drop its Valkey state."""
    from sqlalchemy.ext.asyncio import AsyncEngine

    db: AsyncEngine = db_engine  # type: ignore[assignment]
    async with db.begin() as conn:
        await fail_request(
            conn,
            request.submission_id,
            request_id=request.id,
            reason=reason,
            notice=notice,
        )
    await complete_arena_ai_review_job(valkey_runtime, queue_id)


async def _process_job_online(
    submission_id: str,
    api_key: str,
    sub: object,
    problem: ProblemData,
    db_engine: object,
    valkey_runtime: ValkeyRuntime,
    prefered_language: str,
    interactive_ctx: InteractiveContext | None,
    *,
    request: ReviewRequestRow,
    queue_id: str,
) -> None:
    """Handle an AI review request using the synchronous (online) Responses API path.

    Used for personal-key requests and for immediate platform-key requests. The
    result is stored through the request's terminal transition; a result that
    arrives after the request already ended is discarded.

    Args:
        submission_id: UUID of the ``arena_submissions`` row.
        api_key: The key resolved from the request's frozen key origin.
        sub: ``SubmissionForReview`` dataclass with submission metadata.
        problem: ``ProblemData`` with problem statement and image fields.
        db_engine: Async SQLAlchemy engine for database access.
        valkey_runtime: Connected Valkey runtime for terminal job cleanup.
        prefered_language: User locale for AI review responses.
        interactive_ctx: Interactive-problem context, or None for batch problems.
        request: The pending request being served.
        queue_id: Valkey queue/hash identifier of this job.
    """
    from sqlalchemy.ext.asyncio import AsyncEngine

    from aiassistant.db.queries import SubmissionForReview

    db: AsyncEngine = db_engine  # type: ignore[assignment]
    submission: SubmissionForReview = sub  # type: ignore[assignment]

    interactive_note = build_interactive_note(interactive_ctx) if interactive_ctx is not None else None

    result: ReviewResult = await call_ai_review(
        source_code=submission.source_code,
        problem_statement=problem.problem_statement or "",
        language_id=submission.language_id,
        api_key=api_key,
        model=settings.OPENAI_MODEL,
        max_output_tokens=settings.OPENAI_MAX_OUTPUT_TOKENS,
        input_price=settings.OPENAI_INPUT_TOKEN_PRICE,
        output_price=settings.OPENAI_OUTPUT_TOKEN_PRICE,
        is_platform_key=request.uses_platform_key,
        reasoning_effort=settings.OPENAI_REASONING_EFFORT,
        extra_task_instructions=_prefered_language_instruction(prefered_language),
        image_base64=problem.image_base64,
        image_mime=problem.image_mime,
        image_caption=problem.image_caption,
        interactive_note=interactive_note or None,
    )

    cost_micros = round(result.total_cost * 1_000_000) if result.total_cost is not None else None
    async with db.begin() as conn:
        stored = await complete_request(
            conn,
            submission_id,
            request_id=request.id,
            response_text=result.response_text,
            cost_micros=cost_micros,
            used_platform_key=request.uses_platform_key,
            redaction_path="online",
            redacted=result.redacted,
            redaction_reason=result.redaction_reason,
        )

    await complete_arena_ai_review_job(valkey_runtime, queue_id)
    if not stored:
        logger.info("Online review for request %s discarded: request already ended", request.id)
        return
    logger.info(
        "Online AI review stored for submission %s (tokens=%d, cost=%s)",
        submission_id,
        result.input_tokens + result.output_tokens,
        f"${result.total_cost:.6f}" if result.total_cost is not None else "n/a",
    )


async def _process_job_batch(
    submission_id: str,
    db_engine: object,
    valkey_runtime: ValkeyRuntime,
    *,
    request_id: str | None = None,
    queue_id: str | None = None,
) -> None:
    """Stage a platform-key job for windowed batch accumulation.

    Inserts a ``staged`` row in ``arena_ai_batch_jobs`` (no OpenAI API calls)
    and removes the job from Valkey inflight. The batch flusher loop will later
    collect all staged rows and submit them as one multi-item OpenAI batch.

    The DB row is inserted before the inflight removal so a crash between the
    two leaves a recoverable state: the idempotency guard in ``_process_job``
    detects the non-terminal (staged) row and skips without creating a duplicate.

    Args:
        submission_id: UUID of the ``arena_submissions`` row.
        db_engine: Async SQLAlchemy engine for database access.
        valkey_runtime: Connected Valkey runtime for terminal job cleanup.
        request_id: The request the staged row is created for.
        queue_id: Valkey identifier of the job to clear; defaults to the submission id.
    """
    from sqlalchemy.ext.asyncio import AsyncEngine

    db: AsyncEngine = db_engine  # type: ignore[assignment]

    # (a) Insert staged row — DB is the durable source of truth.
    async with db.begin() as conn:
        await insert_staged_batch_job(conn, submission_id=submission_id, request_id=request_id)

    logger.info("Submission %s staged for windowed batch flush", submission_id)

    # (b) Remove all Valkey job state — safe even if this crashes: reaper will
    # re-enqueue, and the idempotency guard will detect the staged row and clean up.
    await complete_arena_ai_review_job(valkey_runtime, queue_id or request_id or submission_id)


async def _dequeue_loop(
    engine: object,
    valkey_runtime: ValkeyRuntime,
    stop_event: asyncio.Event,
    pause_flag: LivePauseFlag,
    worker_id: str,
) -> None:
    """Poll the AI review queue and process jobs until stop_event is set.

    Args:
        engine: Async SQLAlchemy engine for database access.
        valkey_runtime: Connected Valkey runtime for queue operations.
        stop_event: Event set by the main worker to request shutdown.
        pause_flag: Run-scoped pause flag reconciled from PostgreSQL.
        worker_id: Stable worker identifier for last-job publishing.
    """
    logger.info("Dequeue loop started")
    while not stop_event.is_set():
        if pause_flag.paused:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
                break
            except TimeoutError:
                continue

        try:
            submission_id = await dequeue_arena_ai_review_job_id(valkey_runtime)
        except Exception:
            logger.exception("Failed to dequeue AI review job")
            await asyncio.sleep(settings.AI_POLL_INTERVAL_SECONDS)
            continue

        if submission_id is None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=settings.AI_POLL_INTERVAL_SECONDS)
                break  # stop_event was set during sleep
            except TimeoutError:
                continue

        try:
            await publish_worker_last_job(valkey_runtime, worker_class=WorkerClass.AIASSISTANT, worker_id=worker_id)
        except Exception as exc:
            logger.warning("Failed to publish last-job timestamp: %s", exc)

        try:
            job_hash = await get_ai_review_job_hash(valkey_runtime, submission_id)
            # A request job's hash names both ids; a legacy (or hash-less) item is the
            # submission id itself and _process_job resolves a lost hash from the database.
            job_request_id = job_hash.get("request_id") if job_hash else None
            job_submission_id = (
                job_hash.get("submission_id", submission_id) if job_hash and job_request_id else submission_id
            )
            if job_hash is None or "use_platform_key" not in job_hash:
                resolved_use_platform_key: bool | None = None  # no frozen hint
            else:
                resolved_use_platform_key = job_hash["use_platform_key"].lower() == "true"
            await _process_job(
                job_submission_id,
                engine,
                valkey_runtime,
                use_platform_key=resolved_use_platform_key,
                request_id=job_request_id,
            )
        except Exception:
            logger.exception("Failed to process AI review job %s", submission_id)
            # Job remains in inflight — reaper will recover it

    logger.info("Dequeue loop stopped")


async def _restore_startup_pause_state(
    engine: object,
    worker_id: str,
    pause_flag: LivePauseFlag,
) -> None:
    """Restore the AI assistant pause flag from authoritative PostgreSQL state."""
    await reconcile_worker_pause_state(
        lambda: engine.connect(),  # type: ignore[attr-defined]
        worker_class=WorkerClass.AIASSISTANT.value,
        worker_id=worker_id,
        flag=pause_flag,
        logger=logger,
    )


async def run_ai_worker() -> None:
    """Boot resources, run the dequeue loop and reaper, then shut down gracefully."""
    logger.info("*" * 80)
    logger.info(r"  ___  _____    ___          _     _              _   ".center(80, " "))
    logger.info(r" / _ \|_   _|  / _ \        (_)   | |            | |  ".center(80, " "))
    logger.info(r"/ /_\ \ | |   / /_\ \___ ___ _ ___| |_ __ _ _ __ | |_ ".center(80, " "))
    logger.info(r"|  _  | | |   |  _  / __/ __| / __| __/ _` | '_ \| __|".center(80, " "))
    logger.info(r"| | | |_| |_  | | | \__ \__ \ \__ \ || (_| | | | | |_ ".center(80, " "))
    logger.info(r"\_| |_/\___/  \_| |_/___/___/_|___/\__\__,_|_| |_|\__|".center(80, " "))
    logger.info(" " * 80)
    logger.info(f"Model: OpenAI {settings.OPENAI_MODEL}".center(80, " "))

    banner = f"Starting AI Assistant worker (version {APP_VERSION}, environment {settings.ENVIRONMENT.value})"
    logger.info(banner.center(80, " "))
    logger.info("| Initializing services |".center(80, "-"))
    log_settings(logger, settings)

    worker_id = resolve_worker_id(settings.AI_WORKER_ID)
    started_at = datetime.now(UTC)

    # ---- SecretsManager: load .env.crypto then initialise ----
    from dotenv import load_dotenv

    crypto_env_file = Path(settings.AIASSISTANT_CRYPTO_ENV_FILE)
    if not crypto_env_file.exists():
        logger.error("- Crypto environment file not found: %s", crypto_env_file)
        logger.error("  Create the '%s' file before starting the AI Assistant worker.", crypto_env_file)
        sys.exit(1)

    load_dotenv(crypto_env_file, override=False)

    try:
        secrets_config = SecretsConfig.from_environment()
    except ValueError:
        logger.error(
            "SecretsManager environment variables not found or invalid. "
            "Fix the '%s' file before starting the AI Assistant worker.",
            crypto_env_file,
        )
        sys.exit(1)

    secrets_manager = SecretsManager(secrets_config)
    init_encrypted_string(secrets_manager)
    logger.info("- SecretsManager initialized (active_version=%s)", secrets_manager.get_active_version())

    # ---- Wait for infrastructure ----
    await wait_for_db(settings.db_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
    await wait_for_valkey(settings.valkey_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)

    # ---- Database ----
    engine = create_engine(settings.db_url)
    logger.info("- Database connection pool opened")

    # ---- Valkey ----
    valkey_runtime = ValkeyRuntime(
        valkey_url=settings.valkey_url,
        healthcheck_interval_s=settings.VALKEY_HEALTHCHECK_INTERVAL_SECONDS,
    )
    await valkey_runtime.start()
    logger.info("- Valkey runtime started")
    logger.info("- Worker id: %s", worker_id)

    # ---- Heartbeat file ----
    heartbeat_file = Path(settings.AI_HEARTBEAT_FILE)
    touch_heartbeat(heartbeat_file)
    logger.info("- Heartbeat file: %s", heartbeat_file)

    # ---- Signal handling ----
    stop_event = asyncio.Event()
    flush_trigger = asyncio.Event()
    poll_trigger = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_shutdown(signame: str) -> None:
        logger.info("Received %s — initiating graceful shutdown", signame)
        stop_event.set()

    def _on_trigger(cmd: str) -> None:
        if cmd == WorkerCommandType.FLUSH_NOW.value:
            flush_trigger.set()
        elif cmd == WorkerCommandType.POLL_NOW.value:
            poll_trigger.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _request_shutdown, sig.name)

    logger.info(
        "- Worker configured (poll=%.1fs, stale=%.0fs, reaper=%.0fs, max_requeue=%d, "
        "batch_poll=%.0fs, batch_window=%.0fs, reconcile=%.0fs)",
        settings.AI_POLL_INTERVAL_SECONDS,
        settings.AI_STALE_THRESHOLD_SECONDS,
        settings.AI_REAPER_INTERVAL_SECONDS,
        settings.AI_MAX_REQUEUE_COUNT,
        settings.AI_BATCH_POLL_INTERVAL_SECONDS,
        5 * settings.AI_BATCH_POLL_INTERVAL_SECONDS,
        settings.AI_RECONCILER_INTERVAL_SECONDS,
    )
    if settings.OPENAI_API_KEY:
        logger.info(
            "- Platform key configured — batch path active (input=%.4f$/1M, output=%.4f$/1M)",
            settings.effective_batch_input_price,
            settings.effective_batch_output_price,
        )
    else:
        logger.warning("- No platform key configured — batch path inactive (user keys only)")
    pause_flag = LivePauseFlag()
    command_secret = settings.WORKER_COMMAND_SECRET
    if command_secret:
        await _restore_startup_pause_state(engine, worker_id, pause_flag)

    extra_loops = []
    if command_secret:
        extra_loops.append(
            worker_command_loop(
                valkey_runtime,
                lambda: engine.connect(),
                worker_class=WorkerClass.AIASSISTANT.value,
                worker_id=worker_id,
                secret=command_secret,
                poll_seconds=settings.AI_WORKER_COMMAND_POLL_SECONDS,
                freshness_seconds=settings.AI_WORKER_COMMAND_FRESHNESS_SECONDS,
                nonce_ttl_seconds=settings.AI_WORKER_COMMAND_NONCE_TTL_SECONDS,
                flag=pause_flag,
                stop_event=stop_event,
                logger=logger,
                on_trigger=_on_trigger,
            )
        )
        logger.info("- Pause/resume and trigger command loop started")
    else:
        logger.info("- Pause/resume command loop disabled (NOCA_WORKER_COMMAND_SECRET unset)")
    logger.info("| AI Assistant worker running |".center(80, "-"))

    try:
        await asyncio.gather(
            _dequeue_loop(engine, valkey_runtime, stop_event, pause_flag, worker_id),
            run_reaper_loop(
                valkey_runtime=valkey_runtime,
                stop_event=stop_event,
                logger=logger,
                stale_threshold_s=settings.AI_STALE_THRESHOLD_SECONDS,
                reaper_interval_s=settings.AI_REAPER_INTERVAL_SECONDS,
                max_requeue_count=settings.AI_MAX_REQUEUE_COUNT,
                engine=engine,
            ),
            run_batch_flusher_loop(
                engine=engine,
                stop_event=stop_event,
                logger=logger,
                flush_trigger=flush_trigger,
            ),
            run_batch_poller_loop(
                engine=engine,
                valkey_runtime=valkey_runtime,
                stop_event=stop_event,
                logger=logger,
                poll_trigger=poll_trigger,
            ),
            run_reconciler_loop(
                engine=engine,
                valkey_runtime=valkey_runtime,
                stop_event=stop_event,
                logger=logger,
                reconciler_interval_s=settings.AI_RECONCILER_INTERVAL_SECONDS,
                grace_s=settings.AI_RECONCILER_GRACE_SECONDS,
                batch_size=settings.AI_RECONCILER_BATCH_SIZE,
            ),
            heartbeat_loop(
                heartbeat_file,
                interval_seconds=settings.AI_HEARTBEAT_INTERVAL_SECONDS,
                stop_event=stop_event,
            ),
            worker_presence_loop(
                valkey_runtime,
                worker_class=WorkerClass.AIASSISTANT,
                worker_id=worker_id,
                started_at=started_at,
                interval_seconds=settings.AI_PRESENCE_INTERVAL_SECONDS,
                ttl_seconds=settings.AI_PRESENCE_TTL_SECONDS,
                stop_event=stop_event,
            ),
            *extra_loops,
        )
    finally:
        logger.info("*" * 80)
        remove_heartbeat(heartbeat_file)
        # Suppressed: a Valkey failure while retiring presence must not skip the
        # runtime and database cleanup below. The prune pass bounds the durable
        # presence registry even where the optional health monitor (which runs
        # the same pass periodically) is not deployed.
        with contextlib.suppress(Exception):
            await mark_worker_offline(
                valkey_runtime,
                worker_class=WorkerClass.AIASSISTANT,
                worker_id=worker_id,
            )
            await prune_all_stale_workers(valkey_runtime)
        await valkey_runtime.stop()
        logger.info("Valkey runtime stopped")
        await engine.dispose()
        logger.info("Database connection pool closed")
        logger.info("AI Assistant worker stopped")
        logger.info("*" * 80)


def _run_ai_worker_process() -> None:
    """Worker process body; also used as the watchfiles hot-reload target."""
    configure_logging(logging_level=settings.resolved_log_level)
    try:
        asyncio.run(run_ai_worker())
    except Exception:
        logger.exception("AI Assistant worker failed")
        sys.exit(1)


def main() -> None:
    """Configure logging and run the AI Assistant worker."""
    import shlex

    if settings.ENVIRONMENT == Environment.DEVELOPMENT:
        try:
            from watchfiles import run_process
        except ImportError:
            raise RuntimeError(
                "watchfiles is required for AI Assistant worker hot-reload in development. "
                "Install it with: uv sync --extra dev"
            ) from None
        worker_command = shlex.join(
            [
                sys.executable,
                "-c",
                "from aiassistant.worker import _run_ai_worker_process; _run_ai_worker_process()",
            ]
        )
        try:
            run_process(
                "aiassistant",
                "shared",
                target=worker_command,
                target_type="command",
            )
        except KeyboardInterrupt:
            logger.info("Development reload supervisor stopped")
    else:
        _run_ai_worker_process()


if __name__ == "__main__":
    main()
