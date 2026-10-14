#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The single terminal transition of an AI review request (issue #298, RF-04).

Every path that ends a request -- the synchronous worker, the batch poller, the
stale-batch detector, the flusher and the attempt-budget exhaustion -- goes
through :func:`complete_request` or :func:`fail_request`. Each performs the
conditional ``pending -> terminal`` update first and runs its side effects (review
row, refund, notification, flag clear) only in the transaction where that update
took effect, so duplicated or concurrent events cannot refund or notify twice.

Lock order follows ``arena_account_lifecycle``: the user, then the submission.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from enum import StrEnum

import sqlalchemy as sa
from openai import (
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableEntityError,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from aiassistant.db.batch_queries import BatchJobRow, close_orphan_staged_job, link_staged_job_to_request
from aiassistant.db.credit_queries import refund_ai_credit_for_submission
from aiassistant.db.queries import (
    SubmissionForReview,
    clear_submit_to_ai_flag,
    get_submission_for_review,
    store_ai_review_completed_notification,
    store_ai_review_failed_notification,
    store_ai_review_result,
    store_ai_review_stale_notification,
)
from aiassistant.db.request_queries import ReviewRequestRow, resolve_request, transition_request
from shared.db_schema import arena_ai_batch_jobs
from shared.enumerations import ArenaAIBatchJobStatus, ArenaAIRequestStatus
from shared.services.arena_account_lifecycle import lock_arena_submission
from shared.services.security_events import record_security_event

logger = logging.getLogger(__name__)

# OpenAI failures that a retry cannot fix: the request itself, or the key, is
# rejected. Everything else is recoverable and consumes the durable attempt budget.
TERMINAL_OPENAI_ERRORS: tuple[type[Exception], ...] = (
    AuthenticationError,
    PermissionDeniedError,
    BadRequestError,
    NotFoundError,
    UnprocessableEntityError,
)


class FailureNotice(StrEnum):
    """Which notification a terminal failure sends."""

    PLATFORM = "platform"  # service issue, credits refunded
    USER_KEY = "user_key"  # the personal key is missing or invalid
    STALE = "stale"  # batch did not complete in time


async def complete_request(
    conn: AsyncConnection,
    submission_id: str,
    *,
    request_id: str | None,
    response_text: str,
    cost_micros: int | None,
    used_platform_key: bool,
    redaction_path: str,
    redacted: bool = False,
    redaction_reason: str | None = None,
    use_platform_key_hint: bool | None = None,
    batch_row_id: str | None = None,
) -> bool:
    """Store the review and close the request, once.

    Must run inside a transaction. Returns ``False`` (with no side effects) when
    the submission vanished, no request could be resolved, or the request already
    left ``pending``.
    """
    if not await lock_arena_submission(conn, submission_id):
        return False
    request = await resolve_request(conn, submission_id, request_id=request_id, use_platform_key=use_platform_key_hint)
    if request is None:
        return False
    if batch_row_id is not None:
        await link_staged_job_to_request(conn, batch_row_id, request.id)
    if await transition_request(conn, request.id, ArenaAIRequestStatus.COMPLETED) is None:
        logger.info("Request %s already terminal; ignoring late result", request.id)
        return False
    sub = await get_submission_for_review(conn, submission_id)
    if sub is None:
        return False
    await store_ai_review_result(
        conn,
        submission_id=submission_id,
        response_text=response_text,
        response_at=datetime.now(UTC),
        cost_micros=cost_micros,
        used_platform_key=used_platform_key,
    )
    if redacted:
        await record_security_event(
            conn,
            module="aiassistant",
            event_type="ai_response_redacted",
            severity="warning",
            actor_user_id=sub.user_id,
            actor_label=sub.user_email,
            metadata={"submission_id": submission_id, "path": redaction_path, "reason": redaction_reason},
        )
    await clear_submit_to_ai_flag(conn, submission_id)
    await store_ai_review_completed_notification(conn, sub)
    return True


async def fail_request(
    conn: AsyncConnection,
    submission_id: str,
    *,
    request_id: str | None,
    reason: str,
    notice: FailureNotice = FailureNotice.PLATFORM,
    status: ArenaAIRequestStatus = ArenaAIRequestStatus.FAILED,
    use_platform_key_hint: bool | None = None,
    batch_row_id: str | None = None,
) -> ReviewRequestRow | None:
    """End the request in failure: clear the flag, refund what it charged, notify.

    Must run inside a transaction. Returns the request when this call ended it,
    otherwise ``None`` with no side effects.
    """
    if not await lock_arena_submission(conn, submission_id):
        return None
    request = await resolve_request(conn, submission_id, request_id=request_id, use_platform_key=use_platform_key_hint)
    if request is None:
        return None
    if batch_row_id is not None:
        await link_staged_job_to_request(conn, batch_row_id, request.id)
    ended = await transition_request(conn, request.id, status, failure_reason=reason)
    if ended is None:
        logger.info("Request %s already terminal; ignoring duplicate failure", request.id)
        return None
    await clear_submit_to_ai_flag(conn, submission_id)
    if ended.credits_charged > 0:
        await refund_ai_credit_for_submission(
            conn, ended.user_id, submission_id, amount=ended.credits_charged, request_id=ended.id
        )
    # A request that never left staging must not be sent later nor block a new one.
    await conn.execute(
        sa.update(arena_ai_batch_jobs)
        .where(
            arena_ai_batch_jobs.c.submission_id == submission_id,
            arena_ai_batch_jobs.c.local_status == ArenaAIBatchJobStatus.STAGED.value,
        )
        .values(
            local_status=ArenaAIBatchJobStatus.FAILED.value,
            completed_at=datetime.now(UTC),
            last_error=reason[:255],
        )
    )
    sub: SubmissionForReview | None = await get_submission_for_review(conn, submission_id)
    if sub is not None:
        if notice is FailureNotice.STALE:
            await store_ai_review_stale_notification(conn, sub)
        else:
            await store_ai_review_failed_notification(
                conn,
                sub,
                is_user_key=notice is FailureNotice.USER_KEY,
                credits_refunded=ended.credits_charged,
            )
    return ended


async def adopt_batch_rows(
    engine: AsyncEngine,
    rows: list[BatchJobRow],
    log: logging.Logger,
    *,
    close_orphans: bool = False,
) -> list[BatchJobRow]:
    """Attach each batch row to its pending request, adopting legacy rows (no request id).

    Runs *before* a row changes state, so the original row is the one linked: a
    row that later turns terminal keeps its ``request_id``. A row whose submission
    has nothing pending can never be delivered; with ``close_orphans`` a staged one
    is closed so it neither gets sent nor blocks a new request.

    Returns:
        The rows that have a pending request, with ``request_id`` filled in.
    """
    usable: list[BatchJobRow] = []
    for row in rows:
        async with engine.begin() as conn:
            if not await lock_arena_submission(conn, row.submission_id):
                continue
            request = await resolve_request(conn, row.submission_id, request_id=row.request_id, use_platform_key=True)
            if request is None or not request.is_pending:
                if close_orphans:
                    await close_orphan_staged_job(conn, row.id, "no pending review request")
                    log.warning("Staged job %s has no pending request; closed", row.id)
                continue
            if row.request_id is None:
                await link_staged_job_to_request(conn, row.id, request.id)
            usable.append(replace(row, request_id=request.id))
    return usable
