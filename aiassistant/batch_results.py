#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Terminal-batch result handling for the OpenAI batch poller.

Given a batch that has reached a terminal OpenAI status, these helpers parse
the output/error files, store review results, send notifications, and clean up
uploaded OpenAI files. The orchestration (when to call them) lives in
``aiassistant.batch_poller``.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from aiassistant.batch_status import extract_output_text
from aiassistant.config import settings
from aiassistant.db.batch_queries import (
    claim_batch_job_for_expiry,
    finalize_expired_batch_job,
    get_batch_row_for_event,
)
from aiassistant.guardrails import sanitize_ai_review_response
from aiassistant.request_lifecycle import FailureNotice, complete_request, fail_request
from shared.enumerations import ArenaAIRequestStatus

if TYPE_CHECKING:
    from openai import AsyncOpenAI

    from aiassistant.db.batch_queries import BatchJobRow

# Avoid a hard runtime import of the engine type (only used for annotations)
if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine


async def handle_completed_batch(
    engine: AsyncEngine,
    client: AsyncOpenAI,
    job: BatchJobRow,
    batch: object,
    log: logging.Logger,
) -> tuple[str | None, str | None]:
    """Process a completed OpenAI batch: store results and send notifications.

    Parses the output file line-by-line.  Each successful line stores the
    review result and creates an ``AI_REVIEW_COMPLETED`` notification. Per-line
    failures (``error_file_id``) store a failure notification and clear the
    ``submit_to_ai`` flag so the user can retry.

    Cost is taken from per-line ``response.body.usage`` when available,
    falling back to batch-level usage when absent (single-item batches).

    Args:
        engine: Async SQLAlchemy engine for database access.
        client: Authenticated AsyncOpenAI client.
        job: Batch job row.
        batch: OpenAI batch object (cast from ``Any``).
        log: Logger instance.

    Returns:
        Tuple of (error_file_id, last_error) — both ``None`` when all lines
        succeeded.
    """
    from openai.types.batch import Batch

    b: Batch = batch  # type: ignore[assignment]
    error_file_id: str | None = None
    last_error: str | None = None

    if b.output_file_id:
        output_text = (await client.files.content(b.output_file_id)).text
        for raw_line in output_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                await _store_output_line(engine, record, job, log)
            except Exception:
                log.exception("Failed to process output line for batch %s", job.openai_batch_id)

    if b.error_file_id:
        error_file_id = b.error_file_id
        last_error = await _process_error_file(engine, client, b.error_file_id, job, log)

    return error_file_id, last_error


def _extract_error_object(record: dict) -> dict:  # type: ignore[type-arg]
    """Return the first populated error object found in a batch JSONL line.

    OpenAI places the failure detail in different slots depending on where the
    request failed: a top-level ``error`` for validation failures raised before
    dispatch, and ``response.body.error`` (with ``error`` set to ``null``) for
    errors returned by the target endpoint.

    Args:
        record: Parsed JSON object from a batch output or error file.

    Returns:
        The first non-empty error mapping, or an empty dict when none is present.
    """
    response_obj = record.get("response") or {}
    body = response_obj.get("body") or {}
    candidates = (record.get("error"), response_obj.get("error"), body.get("error"))
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate:
            return candidate
    return {}


def describe_record_error(record: dict, default: str) -> str:  # type: ignore[type-arg]
    """Build a log-friendly description of a failed batch line.

    Args:
        record: Parsed JSON object from a batch output or error file.
        default: Message to use when the line carries no error message.

    Returns:
        The error message, suffixed with the OpenAI error code, error type, and
        HTTP status code when the line reports them.
    """
    error = _extract_error_object(record)
    message = error.get("message") or default
    response_obj = record.get("response") or {}
    parts = (
        ("code", error.get("code")),
        ("type", error.get("type")),
        ("status", response_obj.get("status_code")),
    )
    details = [f"{label}={value}" for label, value in parts if value]
    return f"{message} ({', '.join(details)})" if details else str(message)


async def _process_error_file(
    engine: AsyncEngine,
    client: AsyncOpenAI,
    error_file_id: str,
    job: BatchJobRow,
    log: logging.Logger,
) -> str | None:
    """Process per-request error lines from a batch error file.

    Args:
        engine: Async SQLAlchemy engine for database access.
        client: Authenticated AsyncOpenAI client.
        error_file_id: OpenAI error output file ID.
        job: Batch job row (used as fallback for ``submission_id``).
        log: Logger instance.

    Returns:
        The last error message seen, or ``None`` when no lines were processed.
    """
    last_error: str | None = None
    error_text = (await client.files.content(error_file_id)).text
    for raw_line in error_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
            submission_id = record.get("custom_id", job.submission_id)
            last_error = describe_record_error(record, "Unknown per-request error")
            log.warning(
                "Per-request error for submission %s in batch %s: %s",
                submission_id,
                job.openai_batch_id,
                last_error,
            )
            await _fail_submission(engine, submission_id, reason=last_error, openai_batch_id=job.openai_batch_id)
        except Exception:
            log.exception("Failed to process error line for batch %s", job.openai_batch_id)
    return last_error


async def _store_output_line(
    engine: AsyncEngine,
    record: dict,  # type: ignore[type-arg]
    job: BatchJobRow,
    log: logging.Logger,
) -> None:
    """Parse one JSONL output line and store the review result.

    Args:
        engine: Async SQLAlchemy engine for database access.
        record: Parsed JSON object from the batch output file.
        job: Batch job row (used as fallback for ``submission_id``).
        log: Logger instance.
    """
    submission_id: str = record.get("custom_id", job.submission_id)
    response_obj = record.get("response") or {}
    status_code = response_obj.get("status_code")

    if status_code != 200:
        msg = describe_record_error(record, f"HTTP {status_code}")
        log.warning(
            "Non-200 response for submission %s in batch %s: %s",
            submission_id,
            job.openai_batch_id,
            msg,
        )
        await _fail_submission(engine, submission_id, reason=msg, openai_batch_id=job.openai_batch_id)
        return

    body = response_obj.get("body") or {}
    output_text = extract_output_text(body)
    if not output_text:
        log.warning(
            "Could not extract output text for submission %s in batch %s",
            submission_id,
            job.openai_batch_id,
        )
        return

    sanitized = sanitize_ai_review_response(output_text)
    input_tokens, output_tokens, cost_micros = _compute_cost(body)

    async with engine.begin() as conn:
        # The result belongs to the row submitted in *this* OpenAI batch. If that row
        # is gone (a re-request replaced it) the event is stale and must not touch
        # the submission's newer request.
        batch_row = (
            await get_batch_row_for_event(conn, submission_id, job.openai_batch_id)
            if job.openai_batch_id is not None
            else None
        )
        if batch_row is None:
            log.warning(
                "Result for submission %s in batch %s has no matching batch row; discarded",
                submission_id,
                job.openai_batch_id,
            )
            return
        stored = await complete_request(
            conn,
            submission_id,
            request_id=batch_row.request_id,
            batch_row_id=batch_row.id,
            response_text=sanitized.text,
            cost_micros=cost_micros,
            used_platform_key=True,
            redaction_path="batch",
            redacted=sanitized.redacted,
            redaction_reason=sanitized.reason,
            use_platform_key_hint=True,
        )
    if not stored:
        log.warning("No pending review request for submission %s; batch result discarded", submission_id)
        return

    cost = None if cost_micros is None else cost_micros / 1_000_000
    log.info(
        "Batch review stored for submission %s (tokens=%d, cost=%s)",
        submission_id,
        input_tokens + output_tokens,
        f"${cost:.6f}" if cost is not None else "n/a",
    )


def _compute_cost(body: dict) -> tuple[int, int, int | None]:  # type: ignore[type-arg]
    """Compute token counts and cost (in micro-dollars) from a response body.

    Args:
        body: Parsed ``response.body`` dict from the batch output JSONL.

    Returns:
        Tuple of (input_tokens, output_tokens, cost_micros). ``cost_micros`` is
        ``None`` when no usage information is present.
    """
    usage = body.get("usage") or {}
    input_tokens = int(usage.get("input_tokens", 0))
    output_tokens = int(usage.get("output_tokens", 0))
    if not usage:
        return input_tokens, output_tokens, None
    cost = (input_tokens / 1_000_000) * settings.effective_batch_input_price + (
        output_tokens / 1_000_000
    ) * settings.effective_batch_output_price
    return input_tokens, output_tokens, round(cost * 1_000_000)


async def handle_failed_batch(
    engine: AsyncEngine,
    submission_ids: list[str],
    openai_batch_id: str,
    last_error: str | None,
    log: logging.Logger,
) -> None:
    """Send failure notifications for all submissions in a failed/expired batch.

    Args:
        engine: Async SQLAlchemy engine for database access.
        submission_ids: All submission UUIDs that were bundled in the batch.
        openai_batch_id: OpenAI batch identifier (for logging).
        last_error: Error message to log (if any).
        log: Logger instance.
    """
    log.warning(
        "Batch %s failed (%d submission(s), error=%s)",
        openai_batch_id,
        len(submission_ids),
        last_error,
    )
    for sid in submission_ids:
        await _fail_submission(engine, sid, reason=last_error or "batch failed", openai_batch_id=openai_batch_id)


async def _fail_submission(
    engine: AsyncEngine,
    submission_id: str,
    *,
    reason: str = "batch failure",
    openai_batch_id: str | None = None,
) -> None:
    """End the submission's pending request in failure (flag cleared, credits refunded, user notified).

    Goes through the request's single terminal transition, so a failure delivered
    twice refunds once. No-op when the submission or its request no longer exists.

    Args:
        engine: Async SQLAlchemy engine for database access.
        submission_id: Arena submission identifier.
        reason: Short failure description stored on the request.
        openai_batch_id: The OpenAI batch the failure was reported for. Only the row
            submitted in that batch is eligible; a replaced row means the event is
            stale and the submission's newer request is left alone.
    """
    async with engine.begin() as conn:
        batch_row = (
            await get_batch_row_for_event(conn, submission_id, openai_batch_id) if openai_batch_id is not None else None
        )
        if openai_batch_id is not None and batch_row is None:
            return
        await fail_request(
            conn,
            submission_id,
            request_id=batch_row.request_id if batch_row is not None else None,
            batch_row_id=batch_row.id if batch_row is not None else None,
            reason=reason,
            notice=FailureNotice.PLATFORM,
            use_platform_key_hint=True,
        )


async def handle_stale_batch(
    engine: AsyncEngine,
    jobs: list[BatchJobRow],
    log: logging.Logger,
) -> list[BatchJobRow]:
    """Locally expire stale batch jobs, refunding credit and notifying each user.

    Each submission is processed in its own ``engine.begin()`` transaction so the
    claim, the request's terminal transition (flag-clear, refund, notification),
    and finalization either all commit or all roll back together. If the transaction rolls back (crash mid-step) the row
    reverts to its pre-claim status and is retried on the next cycle. Because the
    row is only ``expired`` after a successful commit, a credit can never be
    refunded without the row being finalized.

    Args:
        engine: Async SQLAlchemy engine for database access.
        jobs: All ``BatchJobRow`` objects sharing one stale ``openai_batch_id``.
        log: Logger instance.

    Returns:
        The subset of ``jobs`` this call actually claimed and expired. Jobs that
        were already terminal or claimed by another worker are excluded, so the
        caller can decide whether the *whole* group was expired before cancelling
        the shared OpenAI batch.
    """
    now = datetime.now(UTC)
    claimed_jobs: list[BatchJobRow] = []
    for job in jobs:
        async with engine.begin() as conn:
            claimed = await claim_batch_job_for_expiry(conn, job.submission_id, job.openai_batch_id)
            if not claimed:
                log.debug(
                    "Submission %s already terminal/claimed; skipping stale expiry",
                    job.submission_id,
                )
                continue
            ended = await fail_request(
                conn,
                job.submission_id,
                request_id=job.request_id,
                batch_row_id=job.id,
                reason="batch window expired",
                notice=FailureNotice.STALE,
                status=ArenaAIRequestStatus.EXPIRED,
                use_platform_key_hint=True,
            )
            await finalize_expired_batch_job(conn, job.submission_id, now)
        claimed_jobs.append(job)
        log.info(
            "Stale submission %s expired; credit_refunded=%s",
            job.submission_id,
            ended is not None and ended.credits_charged > 0,
        )
    return claimed_jobs


async def delete_openai_files(
    client: AsyncOpenAI,
    job: BatchJobRow,
    error_file_id: str | None,
    log: logging.Logger,
) -> list[str]:
    """Delete all OpenAI files associated with a completed or failed batch.

    Errors are suppressed individually so a failure to delete one file does
    not prevent the others from being cleaned up.

    Args:
        client: Authenticated AsyncOpenAI client.
        job: Batch job row containing the file IDs.
        error_file_id: OpenAI error output file ID, or ``None``.
        log: Logger instance.

    Returns:
        The file IDs that could not be deleted (empty when all succeeded), so
        callers can record a durable cleanup error.
    """
    file_ids = [
        fid
        for fid in (
            job.input_file_id,
            job.code_file_id,
            job.statement_file_id,
            error_file_id,
        )
        if fid is not None
    ]
    failed: list[str] = []
    for fid in file_ids:
        try:
            await client.files.delete(fid)
            log.debug("Deleted OpenAI file %s for batch %s", fid, job.openai_batch_id)
        except Exception:
            log.warning("Failed to delete OpenAI file %s for batch %s", fid, job.openai_batch_id)
            failed.append(fid)
    return failed
