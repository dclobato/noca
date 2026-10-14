#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLAlchemy Core queries for ``arena_ai_review_requests`` (issue #298).

One row per AI review request freezes the delivery mode, the key origin and the
credits charged. These helpers never commit; callers own the transaction and the
lock order (user, then submission -- see ``arena_account_lifecycle``).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from shared.db_schema import (
    arena_ai_batch_jobs,
    arena_ai_credit_transactions,
    arena_ai_review_requests,
    arena_submission_ai_reviews,
    arena_submissions,
    arena_users,
)
from shared.enumerations import (
    ARENA_AI_BATCH_JOB_TERMINAL_STATUSES,
    ArenaAIKeySource,
    ArenaAIRequestOrigin,
    ArenaAIRequestStatus,
    ArenaAIReviewMode,
)

logger = logging.getLogger(__name__)

_R = arena_ai_review_requests.c
_TX = arena_ai_credit_transactions.c


@dataclass(frozen=True, slots=True)
class ReviewRequestRow:
    """Frozen facts of one AI review request."""

    id: str
    submission_id: str
    user_id: str
    mode: str
    key_source: str
    origin: str
    credits_charged: int
    status: str
    processing_attempts: int
    batch_send_attempts: int
    adopted_legacy: bool = False

    @property
    def is_pending(self) -> bool:
        """Whether the request has not yet reached a terminal state."""
        return self.status == ArenaAIRequestStatus.PENDING.value

    @property
    def uses_platform_key(self) -> bool:
        """Whether the platform key (credits) funds this request."""
        return self.key_source == ArenaAIKeySource.PLATFORM.value

    @property
    def is_online(self) -> bool:
        """Whether the request is served by the synchronous path."""
        return self.mode == ArenaAIReviewMode.ONLINE.value


_COLUMNS = (
    _R.id,
    _R.submission_id,
    _R.user_id,
    _R.mode,
    _R.key_source,
    _R.origin,
    _R.credits_charged,
    _R.status,
    _R.processing_attempts,
    _R.batch_send_attempts,
    _R.adopted_legacy,
)


def _to_row(row: sa.RowMapping) -> ReviewRequestRow:
    """Convert a mapping over ``arena_ai_review_requests`` columns."""
    return ReviewRequestRow(
        id=str(row["id"]),
        submission_id=str(row["submission_id"]),
        user_id=str(row["user_id"]),
        mode=str(row["mode"]),
        key_source=str(row["key_source"]),
        origin=str(row["origin"]),
        credits_charged=int(row["credits_charged"]),
        status=str(row["status"]),
        processing_attempts=int(row["processing_attempts"]),
        batch_send_attempts=int(row["batch_send_attempts"]),
        adopted_legacy=bool(row["adopted_legacy"]),
    )


async def get_request(conn: AsyncConnection, request_id: str) -> ReviewRequestRow | None:
    """Return the request with ``request_id``, or ``None``."""
    row = (await conn.execute(sa.select(*_COLUMNS).where(_R.id == request_id))).mappings().first()
    return _to_row(row) if row is not None else None


async def get_pending_request(conn: AsyncConnection, submission_id: str) -> ReviewRequestRow | None:
    """Return the single pending request of a submission, or ``None``."""
    stmt = sa.select(*_COLUMNS).where(
        _R.submission_id == submission_id, _R.status == ArenaAIRequestStatus.PENDING.value
    )
    row = (await conn.execute(stmt)).mappings().first()
    return _to_row(row) if row is not None else None


async def _legacy_consumption(conn: AsyncConnection, submission_id: str) -> tuple[str, int] | None:
    """Return ``(transaction_id, amount)`` of the unrefunded, unlinked consumption, if any.

    Only a consumption with no request reference qualifies, and only when no
    unlinked refund was written for the submission at or after it. A consumption
    already tied to another request, or already refunded, must never finance (or
    produce a refund for) an adopted request.
    """
    consumption = (
        (
            await conn.execute(
                sa.select(_TX.id, _TX.amount, _TX.created_at)
                .where(
                    _TX.submission_id == submission_id,
                    _TX.transaction_type == "consumption",
                    _TX.request_id.is_(None),
                )
                .order_by(_TX.created_at.desc())
                .limit(1)
            )
        )
        .mappings()
        .first()
    )
    if consumption is None:
        return None
    refunded = await conn.scalar(
        sa.select(sa.func.count())
        .select_from(arena_ai_credit_transactions)
        .where(
            _TX.submission_id == submission_id,
            _TX.transaction_type == "refund",
            _TX.request_id.is_(None),
            _TX.created_at >= consumption["created_at"],
        )
    )
    if refunded:
        return None
    return str(consumption["id"]), -int(consumption["amount"])


async def _resolve_legacy_key_source(
    conn: AsyncConnection,
    submission_id: str,
    user_id: str,
    *,
    use_platform_key: bool | None,
    consumption: tuple[str, int] | None,
) -> ArenaAIKeySource:
    """Decide the key origin of a legacy request: job hint, then evidence, then profile."""
    if use_platform_key is not None:
        return ArenaAIKeySource.PLATFORM if use_platform_key else ArenaAIKeySource.USER
    active_batch = await conn.scalar(
        sa.select(sa.func.count())
        .select_from(arena_ai_batch_jobs)
        .where(
            arena_ai_batch_jobs.c.submission_id == submission_id,
            arena_ai_batch_jobs.c.local_status.not_in(ARENA_AI_BATCH_JOB_TERMINAL_STATUSES),
        )
    )
    if active_batch or consumption is not None:
        return ArenaAIKeySource.PLATFORM
    has_key = await conn.scalar(sa.select(arena_users.c["_ai_api_key"].is_not(None)).where(arena_users.c.id == user_id))
    return ArenaAIKeySource.USER if has_key else ArenaAIKeySource.PLATFORM


async def adopt_legacy_request(
    conn: AsyncConnection,
    submission_id: str,
    *,
    use_platform_key: bool | None = None,
) -> ReviewRequestRow | None:
    """Return the pending request of a submission, creating it for a legacy flag once.

    A submission flagged ``submit_to_ai`` with no review and no pending request can
    only come from before request records existed (new requests create the record
    and the flag in one transaction). The first caller creates the request under
    the submission lock; concurrent callers reuse it (the partial unique index is
    the backstop). Adoption never debits: an existing, unrefunded, unlinked
    consumption is linked to the new request and defines ``credits_charged``;
    without one the request is recorded with 0 credits and the gap is logged.

    The caller must hold the user and submission locks.

    Args:
        conn: Active connection inside a transaction.
        submission_id: Arena submission UUID.
        use_platform_key: The legacy job's frozen key choice, when known.

    Returns:
        The pending request, or ``None`` when there is nothing to adopt (no flag,
        or a review already exists).
    """
    pending = await get_pending_request(conn, submission_id)
    if pending is not None:
        return pending

    sub = (
        (
            await conn.execute(
                sa.select(arena_submissions.c.user_id, arena_submissions.c.submit_to_ai).where(
                    arena_submissions.c.id == submission_id
                )
            )
        )
        .mappings()
        .first()
    )
    if sub is None or not sub["submit_to_ai"]:
        return None
    reviewed = await conn.scalar(
        sa.select(arena_submission_ai_reviews.c.submission_id).where(
            arena_submission_ai_reviews.c.submission_id == submission_id
        )
    )
    if reviewed is not None:
        return None

    user_id = str(sub["user_id"])
    consumption = await _legacy_consumption(conn, submission_id)
    key_source = await _resolve_legacy_key_source(
        conn, submission_id, user_id, use_platform_key=use_platform_key, consumption=consumption
    )
    credits = 0
    request_id = str(uuid.uuid4())
    if key_source is ArenaAIKeySource.PLATFORM:
        if consumption is None:
            logger.warning(
                "Adopting legacy platform AI review for submission %s without a consumption row; "
                "recording 0 credits charged",
                submission_id,
            )
        else:
            credits = consumption[1]
    mode = ArenaAIReviewMode.BATCH if key_source is ArenaAIKeySource.PLATFORM else ArenaAIReviewMode.ONLINE
    await conn.execute(
        arena_ai_review_requests.insert().values(
            id=request_id,
            submission_id=submission_id,
            user_id=user_id,
            mode=mode.value,
            key_source=key_source.value,
            origin=ArenaAIRequestOrigin.USER.value,
            credits_charged=credits,
            status=ArenaAIRequestStatus.PENDING.value,
            adopted_legacy=True,
        )
    )
    if consumption is not None and key_source is ArenaAIKeySource.PLATFORM:
        await conn.execute(
            arena_ai_credit_transactions.update().where(_TX.id == consumption[0]).values(request_id=request_id)
        )
    await link_active_batch_row(conn, submission_id, request_id)
    return await get_request(conn, request_id)


async def link_active_batch_row(conn: AsyncConnection, submission_id: str, request_id: str) -> None:
    """Attach a non-terminal, unlinked batch row of the submission to ``request_id``."""
    await conn.execute(
        sa.update(arena_ai_batch_jobs)
        .where(
            arena_ai_batch_jobs.c.submission_id == submission_id,
            arena_ai_batch_jobs.c.request_id.is_(None),
            arena_ai_batch_jobs.c.local_status.not_in(ARENA_AI_BATCH_JOB_TERMINAL_STATUSES),
        )
        .values(request_id=request_id)
    )


async def resolve_request(
    conn: AsyncConnection,
    submission_id: str,
    *,
    request_id: str | None = None,
    use_platform_key: bool | None = None,
) -> ReviewRequestRow | None:
    """Find the request an event belongs to, adopting a legacy one when needed.

    With a ``request_id`` the request is returned as stored (possibly terminal, so
    the caller's transition becomes a no-op). Without one -- a legacy event -- the
    submission's adopted request is used, or the legacy flag is adopted.
    """
    if request_id is not None:
        return await get_request(conn, request_id)
    pending = await get_pending_request(conn, submission_id)
    if pending is not None:
        # A legacy event (no request id) may only bind a request that was itself
        # adopted from legacy state, never one a current Arena created.
        return pending if pending.adopted_legacy else None
    return await adopt_legacy_request(conn, submission_id, use_platform_key=use_platform_key)


async def begin_processing_attempt(conn: AsyncConnection, request_id: str, max_attempts: int) -> int | None:
    """Atomically count one processing attempt for a pending request.

    Returns:
        The new attempt number, or ``None`` when the request is no longer pending
        or its budget (``max_attempts``) is exhausted.
    """
    row = (
        await conn.execute(
            sa.update(arena_ai_review_requests)
            .where(
                _R.id == request_id,
                _R.status == ArenaAIRequestStatus.PENDING.value,
                _R.processing_attempts < max_attempts,
            )
            .values(processing_attempts=_R.processing_attempts + 1)
            .returning(_R.processing_attempts)
        )
    ).first()
    return int(row[0]) if row is not None else None


async def begin_batch_send_attempts(
    conn: AsyncConnection, request_ids: list[str], max_attempts: int
) -> tuple[list[str], list[str]]:
    """Count one batch send attempt for each still-eligible pending request.

    Returns:
        ``(started, exhausted)``: ids whose attempt was recorded, and ids that are
        still pending with their send budget already spent.
    """
    if not request_ids:
        return [], []
    started_rows = (
        await conn.execute(
            sa.update(arena_ai_review_requests)
            .where(
                _R.id.in_(request_ids),
                _R.status == ArenaAIRequestStatus.PENDING.value,
                _R.batch_send_attempts < max_attempts,
            )
            .values(batch_send_attempts=_R.batch_send_attempts + 1)
            .returning(_R.id)
        )
    ).all()
    started = [str(r[0]) for r in started_rows]
    left = [rid for rid in request_ids if rid not in set(started)]
    exhausted: list[str] = []
    if left:
        rows = (
            await conn.execute(sa.select(_R.id).where(_R.id.in_(left), _R.status == ArenaAIRequestStatus.PENDING.value))
        ).all()
        exhausted = [str(r[0]) for r in rows]
    return started, exhausted


async def transition_request(
    conn: AsyncConnection,
    request_id: str,
    status: ArenaAIRequestStatus,
    *,
    failure_reason: str | None = None,
) -> ReviewRequestRow | None:
    """Move a request out of ``pending`` exactly once.

    Returns:
        The request as it was when it left ``pending``, or ``None`` when another
        event already ended it (the caller must then have no side effects).
    """
    values: dict[str, object] = {"status": status.value, "completed_at": datetime.now(UTC)}
    if failure_reason is not None:
        values["failure_reason"] = failure_reason[:255]
    row = (
        (
            await conn.execute(
                sa.update(arena_ai_review_requests)
                .where(_R.id == request_id, _R.status == ArenaAIRequestStatus.PENDING.value)
                .values(**values)
                .returning(*_COLUMNS)
            )
        )
        .mappings()
        .first()
    )
    return _to_row(row) if row is not None else None


async def get_send_exhausted_requests(conn: AsyncConnection, request_ids: list[str], max_attempts: int) -> list[str]:
    """Return the still-pending requests among ``request_ids`` whose send budget is spent."""
    if not request_ids:
        return []
    rows = (
        await conn.execute(
            sa.select(_R.id).where(
                _R.id.in_(request_ids),
                _R.status == ArenaAIRequestStatus.PENDING.value,
                _R.batch_send_attempts >= max_attempts,
            )
        )
    ).all()
    return [str(r[0]) for r in rows]
