#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Dispatcher of the class-notice email outbox (issue #294).

The publication transaction leaves ``scheduled`` rows in
``arena_class_announcement_email_outbox``. This loop, started in the Arena
lifespan, moves them to the shared mail queue and follows them to an outcome:

1. **Claim.** A batch of due rows is claimed with ``FOR UPDATE SKIP LOCKED``,
   a lease and an owner token, so replicas never take the same row and a
   claim abandoned by a crashed replica is taken again once its lease ends.
   Every later write of a claimed row must present the token and match the
   ``claimed`` state; a worker that lost its lease changes nothing.
2. **Enqueue.** ``EmailService.send_email`` with the row's stable ``job_id``,
   ``rate_key = class:<id>`` and ``actor_key=None``. The row is locked and its
   claim re-checked first, so an account deletion that already cascaded the
   row away stops the handoff and one that arrives later waits for it. The
   shared queue deduplicates atomically, so a crash between the enqueue and
   the row update is repaired by repeating the call: the result is
   ``deduplicated`` and the row becomes ``enqueued``. A refusal returns the
   row to ``scheduled`` with a backoff.
3. **Recovery deadline.** Nothing is enqueued after the row's ``recover_until``
   (see ``arena_class_board_email_outbox_service``). Time is read per row, and
   locking and enqueue share a timeout at the earlier of the lease end and that
   deadline, so a slow batch or a short job TTL is handled by the same rule.
   Rows past the deadline are settled from the queue's state record instead of
   being sent: a record is adopted, no record becomes ``dispatch_expired``
   (outcome unconfirmed, never re-sent).
4. **Reconcile.** ``enqueued`` rows are read back through ``get_mail_job_state``
   in rotating batches. Queue outcomes are stored as they are; a missing record
   becomes ``lost`` (unconfirmed, never re-sent). ``enqueued`` is not
   ``delivered``: only the mailer's own outcome says so, and even
   ``delivered`` means the provider accepted the message.
5. **Prune.** Terminal rows older than the queue's deduplication horizon are
   deleted. No other table is touched and no code path ever recreates a row.

Delivery stays at-least-once: a crash after the provider accepted a message and
before the mailer recorded it may send the email twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from arena.services.arena_class_board_email_outbox_service import TERMINAL_STATES, OutboxState
from shared.db_schema.arena import arena_class_announcement_email_outbox as outbox
from shared.queue_schema import MailJobState
from shared.services.email_service import EmailService
from shared.services.valkey_service.mail_queue import (
    MailQueueUnavailableError,
    get_mail_job_state,
    mail_state_horizon_seconds,
)

#: Seconds between sweeps when nothing wakes the loop.
POLL_INTERVAL_SECONDS = 30.0
#: Lease of a claim, which also bounds one enqueue call.
CLAIM_LEASE_SECONDS = 120
#: Rows claimed per sweep, read back per sweep, and deleted per sweep.
CLAIM_BATCH = 50
RECONCILE_BATCH = 200
PRUNE_BATCH = 500
#: Backoff after a failed enqueue: ``BACKOFF_BASE * 2 ** attempts``, capped.
BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 600

_QUEUED_STATES = {MailJobState.QUEUED, MailJobState.DEFERRED}


@dataclass(frozen=True, slots=True)
class ClaimedRow:
    """A row this worker holds the claim of."""

    announcement_id: str
    user_id: str
    job_id: str
    rate_key: str
    to_email: str
    to_name: str | None
    subject: str
    text_body: str
    attempts: int
    recover_until: datetime
    lease_expires_at: datetime
    token: str


@dataclass(slots=True)
class CycleStats:
    """What one sweep did, for logs and tests."""

    claimed: int = 0
    enqueued: int = 0
    retried: int = 0
    settled: int = 0
    reconciled: int = 0
    pruned: int = 0
    stale: int = 0


def _aware(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC datetime (SQLite hands back naive ones)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(BACKOFF_BASE_SECONDS * 2**attempts, BACKOFF_MAX_SECONDS))


def _outcome_state(queue_state: MailJobState) -> OutboxState:
    """Map a terminal queue state onto the outbox vocabulary."""
    return OutboxState(queue_state.value)


async def claim_batch(
    session: AsyncSession, *, worker_id: str, now: datetime, limit: int = CLAIM_BATCH
) -> list[ClaimedRow]:
    """Claim due rows, including rows whose previous claim's lease ended.

    There is deliberately no deadline term: a row past ``recover_until`` is
    claimed too and settled by :func:`process_row` without being enqueued.

    Args:
        session: Session; the caller commits.
        worker_id: Identity stored in ``claimed_by``.
        now: Current instant.
        limit: Maximum rows to claim.

    Returns:
        list[ClaimedRow]: The claimed rows with their owner token.
    """
    due = or_(
        and_(outbox.c.state == OutboxState.SCHEDULED.value, outbox.c.next_attempt_at <= now),
        and_(outbox.c.state == OutboxState.CLAIMED.value, outbox.c.claim_expires_at < now),
    )
    rows = (
        (
            await session.execute(
                select(outbox)
                .where(due)
                .order_by(outbox.c.next_attempt_at, outbox.c.announcement_id, outbox.c.user_id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        .mappings()
        .all()
    )
    claimed: list[ClaimedRow] = []
    lease_expires_at = now + timedelta(seconds=CLAIM_LEASE_SECONDS)
    for row in rows:
        token = str(uuid.uuid4())
        await session.execute(
            update(outbox)
            .where(outbox.c.announcement_id == row["announcement_id"], outbox.c.user_id == row["user_id"])
            .values(
                state=OutboxState.CLAIMED.value,
                claim_token=token,
                claimed_by=worker_id,
                claim_expires_at=lease_expires_at,
            )
        )
        claimed.append(
            ClaimedRow(
                announcement_id=row["announcement_id"],
                user_id=row["user_id"],
                job_id=row["job_id"],
                rate_key=row["rate_key"],
                to_email=row["to_email"],
                to_name=row["to_name"],
                subject=row["subject"],
                text_body=row["text_body"],
                attempts=int(row["attempts"]),
                recover_until=_aware(row["recover_until"]),
                lease_expires_at=lease_expires_at,
                token=token,
            )
        )
    return claimed


async def _write_claimed(session: AsyncSession, row: ClaimedRow, **values: Any) -> bool:
    """Apply ``values`` only while this worker still owns the claim.

    Returns:
        bool: ``False`` when the lease was lost and another owner took the row.
    """
    result = await session.execute(
        update(outbox)
        .where(
            outbox.c.announcement_id == row.announcement_id,
            outbox.c.user_id == row.user_id,
            outbox.c.state == OutboxState.CLAIMED.value,
            outbox.c.claim_token == row.token,
        )
        .values(claim_token=None, claimed_by=None, claim_expires_at=None, **values)
    )
    await session.commit()
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def _release(session: AsyncSession, row: ClaimedRow, *, now: datetime, error: str, count_attempt: bool) -> bool:
    """Return a claimed row to ``scheduled`` with a backoff and the error."""
    attempts = row.attempts + (1 if count_attempt else 0)
    return await _write_claimed(
        session,
        row,
        state=OutboxState.SCHEDULED.value,
        attempts=attempts,
        last_error=error[:1000],
        next_attempt_at=now + _backoff(row.attempts if count_attempt else 0),
    )


async def _settle_from_queue(
    session: AsyncSession, row: ClaimedRow, *, runtime: Any, now: datetime
) -> OutboxState | None:
    """Resolve a row that may no longer be enqueued from the queue's state record.

    Returns:
        OutboxState | None: The state written, or ``None`` when the queue could
        not be read (the row is released for a later sweep) or the lease was lost.
    """
    try:
        queue_state = await get_mail_job_state(runtime, row.job_id)
    except MailQueueUnavailableError as exc:
        await _release(session, row, now=now, error=str(exc), count_attempt=False)
        return None
    if queue_state is None:
        state = OutboxState.DISPATCH_EXPIRED
        values: dict[str, Any] = {"completed_at": now}
    elif queue_state in _QUEUED_STATES:
        state = OutboxState.ENQUEUED
        values = {"enqueued_at": now, "last_reconciled_at": now}
    else:
        state = _outcome_state(queue_state)
        values = {"enqueued_at": now, "completed_at": now, "last_reconciled_at": now}
    written = await _write_claimed(session, row, state=state.value, **values)
    return state if written else None


async def process_row(
    session: AsyncSession, row: ClaimedRow, *, email_service: EmailService, runtime: Any, now: datetime
) -> str:
    """Enqueue one claimed row, or settle it when its recovery window closed.

    Args:
        session: Session; each outcome is committed.
        row: A row claimed by this worker.
        email_service: Shared email service; its queue deduplicates by ``job_id``.
        runtime: Valkey runtime used to read the job state.
        now: The instant this row's turn starts (not the sweep's start).

    Returns:
        str: ``"enqueued"``, ``"retry"``, ``"settled"``, ``"stale"`` (lease lost
        or the row is gone, or time ran out before handoff) or ``"outage"`` (the
        queue refused; the caller stops the sweep).
    """
    if now >= row.recover_until:
        state = await _settle_from_queue(session, row, runtime=runtime, now=now)
        return "settled" if state is not None else "retry"
    started = time.monotonic()
    # Lock acquisition and enqueue share the remaining claim/recovery budget.
    budget = min(row.lease_expires_at, row.recover_until) - now
    if row.lease_expires_at <= now:
        return "stale"
    # Lock the row and re-check ownership before handing the message over. An
    # account deletion cascades through this row, so it either already removed
    # it (nothing is enqueued) or waits until the handoff is recorded.
    handoff_started = False
    try:
        async with asyncio.timeout(budget.total_seconds()):
            owned = await session.scalar(
                select(outbox.c.claim_token)
                .where(
                    outbox.c.announcement_id == row.announcement_id,
                    outbox.c.user_id == row.user_id,
                    outbox.c.state == OutboxState.CLAIMED.value,
                    outbox.c.claim_token == row.token,
                )
                .with_for_update()
            )
            current = now + timedelta(seconds=time.monotonic() - started)
            if owned is None or current >= min(row.lease_expires_at, row.recover_until):
                await session.rollback()
                return "stale"
            handoff_started = True
            await email_service.send_email(
                to_email=row.to_email,
                to_name=row.to_name,
                subject=row.subject,
                text_body=row.text_body,
                actor_key=None,
                job_id=row.job_id,
                rate_key=row.rate_key,
            )
    except Exception as exc:  # noqa: BLE001 -- provider, timeout and driver errors all mean "not enqueued"
        # A cancelled database query leaves its transaction unusable. Roll back
        # before any retry write, and never wait on the same lock again here.
        await session.rollback()
        if not handoff_started:
            if isinstance(exc, TimeoutError):
                return "stale"
            raise
        finished = now + timedelta(seconds=time.monotonic() - started)
        released = await _release(session, row, now=finished, error=f"{type(exc).__name__}: {exc}", count_attempt=True)
        return "outage" if released else "stale"
    written = await _write_claimed(
        session,
        row,
        state=OutboxState.ENQUEUED.value,
        attempts=row.attempts + 1,
        enqueued_at=now + timedelta(seconds=time.monotonic() - started),
        last_error=None,
    )
    return "enqueued" if written else "stale"


async def reconcile_batch(session: AsyncSession, *, runtime: Any, now: datetime, limit: int = RECONCILE_BATCH) -> int:
    """Read the queue outcome of ``enqueued`` rows, least recently checked first.

    Every row read is stamped, so unchanged queued rows rotate instead of
    pinning the front of the next batch.

    Args:
        session: Session; committed once per call.
        runtime: Valkey runtime.
        now: Current instant.
        limit: Maximum rows to read.

    Returns:
        int: Number of rows examined; ``0`` when the queue is unreachable.
    """
    rows = (
        await session.execute(
            select(outbox.c.announcement_id, outbox.c.user_id, outbox.c.job_id)
            .where(outbox.c.state == OutboxState.ENQUEUED.value)
            .order_by(outbox.c.last_reconciled_at.asc().nulls_first(), outbox.c.announcement_id, outbox.c.user_id)
            .limit(limit)
        )
    ).all()
    examined = 0
    for announcement_id, user_id, job_id in rows:
        try:
            queue_state = await get_mail_job_state(runtime, job_id)
        except MailQueueUnavailableError:
            break
        examined += 1
        values: dict[str, Any] = {"last_reconciled_at": now}
        if queue_state is None:
            values.update(state=OutboxState.LOST.value, completed_at=now, last_error="queue state record is gone")
        elif queue_state not in _QUEUED_STATES:
            values.update(state=_outcome_state(queue_state).value, completed_at=now)
        await session.execute(
            update(outbox)
            .where(
                outbox.c.announcement_id == announcement_id,
                outbox.c.user_id == user_id,
                outbox.c.state == OutboxState.ENQUEUED.value,
            )
            .values(**values)
        )
    await session.commit()
    return examined


async def prune_batch(session: AsyncSession, *, job_ttl_seconds: int, now: datetime, limit: int = PRUNE_BATCH) -> int:
    """Delete terminal rows older than the queue's deduplication horizon.

    Non-terminal rows are never deleted.

    Args:
        session: Session; committed once per call.
        job_ttl_seconds: Configured mail-queue job TTL.
        now: Current instant.
        limit: Maximum rows to delete.

    Returns:
        int: Rows deleted.
    """
    cutoff = now - timedelta(seconds=mail_state_horizon_seconds(job_ttl_seconds))
    doomed = (
        select(outbox.c.announcement_id, outbox.c.user_id)
        .where(outbox.c.state.in_(TERMINAL_STATES), outbox.c.completed_at < cutoff)
        .limit(limit)
    )
    result = await session.execute(delete(outbox).where(tuple_(outbox.c.announcement_id, outbox.c.user_id).in_(doomed)))
    await session.commit()
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def run_cycle(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    email_service: EmailService,
    runtime: Any,
    worker_id: str,
    job_ttl_seconds: int,
    now: datetime | None = None,
    logger: logging.Logger | None = None,
) -> CycleStats:
    """Run one claim, enqueue, reconcile and prune sweep.

    Args:
        session_factory: Arena session factory; every phase uses its own session.
        email_service: Shared email service.
        runtime: Valkey runtime.
        worker_id: This replica's identity.
        job_ttl_seconds: Configured mail-queue job TTL.
        now: Current instant (injectable for tests).
        logger: Logger for per-row problems.

    Returns:
        CycleStats: What the sweep did.
    """
    log = logger or logging.getLogger(__name__)
    stats = CycleStats()
    moment = now or datetime.now(UTC)
    started = time.monotonic()

    def current() -> datetime:
        """The instant of this call: the sweep's start plus the time it has run."""
        return moment + timedelta(seconds=time.monotonic() - started)

    async with session_factory() as session:
        claimed = await claim_batch(session, worker_id=worker_id, now=moment)
        await session.commit()
    stats.claimed = len(claimed)
    outage = False
    for index, row in enumerate(claimed):
        async with session_factory() as session:
            if outage:
                await _release(session, row, now=current(), error="mail queue unavailable", count_attempt=False)
                stats.retried += 1
                continue
            outcome = await process_row(session, row, email_service=email_service, runtime=runtime, now=current())
        if outcome == "enqueued":
            stats.enqueued += 1
        elif outcome == "settled":
            stats.settled += 1
        elif outcome == "stale":
            stats.stale += 1
        else:
            stats.retried += 1
            if outcome == "outage":
                outage = True
                log.warning(
                    "Class notice email: queue refused a job; releasing %d claimed rows", len(claimed) - index - 1
                )
    async with session_factory() as session:
        stats.reconciled = await reconcile_batch(session, runtime=runtime, now=moment)
    async with session_factory() as session:
        stats.pruned = await prune_batch(session, job_ttl_seconds=job_ttl_seconds, now=moment)
    return stats


async def run_dispatcher(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    email_service: EmailService,
    runtime: Any,
    worker_id: str,
    job_ttl_seconds: int,
    wake_event: asyncio.Event,
    stop_event: asyncio.Event,
    logger: logging.Logger,
    poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
) -> None:
    """Sweep at startup, then on every wake-up or poll interval, until stopped.

    A sweep that raises is logged and retried at the next interval: the rows
    stay in the database, which is the whole point of the outbox.

    Args:
        session_factory: Arena session factory.
        email_service: Shared email service.
        runtime: Valkey runtime.
        worker_id: This replica's identity.
        job_ttl_seconds: Configured mail-queue job TTL.
        wake_event: Set by the publish route after a commit.
        stop_event: Set at shutdown.
        logger: Logger.
        poll_interval_seconds: Longest pause between sweeps.
    """
    while not stop_event.is_set():
        wake_event.clear()
        try:
            stats = await run_cycle(
                session_factory,
                email_service=email_service,
                runtime=runtime,
                worker_id=worker_id,
                job_ttl_seconds=job_ttl_seconds,
                logger=logger,
            )
            if stats.claimed or stats.reconciled or stats.pruned:
                logger.info("Class notice email sweep: %s", stats)
        except Exception:
            logger.exception("Class notice email sweep failed; it will be retried")
        waiters = [asyncio.ensure_future(wake_event.wait()), asyncio.ensure_future(stop_event.wait())]
        try:
            await asyncio.wait(waiters, timeout=poll_interval_seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*waiters, return_exceptions=True)
