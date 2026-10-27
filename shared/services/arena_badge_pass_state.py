#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The badge loop's cycle-state row: watermark, schedule and pass progress (#323).

``arena_badge_cycle_state`` is a singleton. Every cycle locks it ``FOR UPDATE``
in each transaction it runs. Besides the incremental watermark
(``last_processed_at``) and the schedule (``last_reconciled_at``), it holds the
durable progress of a full pass committed one page at a time: the ``pass_*``
columns, all ``NULL`` while no pass is pending.

Watermark rule. A completed full pass sets
``last_processed_at = max(prior, start)``, where ``start`` is when the pass began
(the logical ``now`` for a single-transaction pass), never the newest
``finished_at`` it happened to see. Every judgment that finishes after the start
is then re-scanned by the next incremental pass. Like the incremental pass
itself, this assumes a judgment commits within ``lookback_seconds`` of its
``finished_at``; a later commit is picked up by the next full pass. ``max``
keeps the watermark monotonic. While a pass is pending, no incremental pass
advances the watermark.

Exclusion. :data:`CYCLE_LOCK_KEY` names the advisory lock every badge cycle
takes. A single-transaction cycle takes it for its transaction
(:func:`lock_cycle_transaction`); a cycle that commits pages holds it at session
level across its commits.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_badge_cycle_state
from shared.db_schema.arena.arena_badge_cycle_state import BADGE_CYCLE_STATE_ID, BADGE_PASS_COLUMNS
from shared.services.arena_account_lifecycle import acquire_arena_transaction_lock
from shared.services.arena_badge_data import as_utc
from shared.services.arena_badge_writer import BadgeWriteCounts, add_counts

__all__ = [
    "CYCLE_LOCK_KEY",
    "PendingPass",
    "abandon_pass",
    "advance_pass",
    "complete_owned_pass",
    "finish_full_pass",
    "finish_incremental",
    "is_full_pass_due",
    "load_state_for_update",
    "lock_cycle_transaction",
    "pending_pass",
    "resume_pass",
    "start_pass",
]

#: Name of the advisory lock that serializes every badge cycle.
CYCLE_LOCK_KEY = "noca.arena_badge_cycle"

_STATE = arena_badge_cycle_state
_THIS_ROW = _STATE.c.id == BADGE_CYCLE_STATE_ID
_CLEARED: dict[str, object] = dict.fromkeys(BADGE_PASS_COLUMNS)


@dataclass(frozen=True)
class PendingPass:
    """The durable progress of a full pass that has not completed.

    Attributes:
        pass_id: The pass's identity.
        now: Its logical instant, reused by every page and on resume.
        started_at: When it began.
        rules_version: The ``BADGE_RULES_VERSION`` it was created with.
        cursor: The last user id whose page committed, or ``None`` before the first.
        batches: Pages committed so far.
        counts: Rows inserted, re-anchored and revoked, and users notified, so far.
        attempts: Starts and resumes so far.
    """

    pass_id: str
    now: datetime
    started_at: datetime
    rules_version: int
    cursor: str | None
    batches: int
    counts: BadgeWriteCounts
    attempts: int


async def lock_cycle_transaction(session: AsyncSession) -> None:
    """Wait for any other badge cycle, then hold the cycle lock until this transaction ends."""
    await acquire_arena_transaction_lock(session, CYCLE_LOCK_KEY)


async def load_state_for_update(session: AsyncSession, now: datetime) -> Row[Any] | None:
    """Ensure the singleton state row exists and lock it for this transaction."""
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    await session.execute(
        insert(_STATE).values(id=BADGE_CYCLE_STATE_ID, updated_at=now).on_conflict_do_nothing(index_elements=["id"])
    )
    return (await session.execute(select(_STATE).where(_THIS_ROW).with_for_update())).first()


def pending_pass(state: Row[Any] | None) -> PendingPass | None:
    """Return the pass the state row records as pending, or ``None``."""
    if state is None or state.pass_id is None:
        return None
    return PendingPass(
        pass_id=state.pass_id,
        now=as_utc(state.pass_now),
        started_at=as_utc(state.pass_started_at),
        rules_version=state.pass_rules_version,
        cursor=state.pass_cursor,
        batches=state.pass_batches or 0,
        counts=BadgeWriteCounts(
            inserted=state.pass_inserted or 0,
            reanchored=state.pass_reanchored or 0,
            revoked=state.pass_revoked or 0,
            notified=state.pass_notified or 0,
        ),
        attempts=state.pass_attempts or 0,
    )


def is_full_pass_due(state: Row[Any] | None, now: datetime, interval_seconds: int) -> bool:
    """Return whether the schedule calls for a full pass: none yet, or the last is ``interval_seconds`` old."""
    last = state.last_reconciled_at if state is not None else None
    return last is None or (now - as_utc(last)).total_seconds() >= interval_seconds


def _watermark(prior: datetime | None, start: datetime) -> datetime:
    """Return the watermark a completed full pass leaves: monotonic, never past its start."""
    return start if prior is None else max(as_utc(prior), start)


async def finish_incremental(
    session: AsyncSession, state: Row[Any] | None, now: datetime, newest_seen: datetime | None
) -> None:
    """Record an incremental pass: advance the watermark unless a full pass is pending."""
    values: dict[str, object] = {"updated_at": now}
    if pending_pass(state) is None:
        prior = state.last_processed_at if state is not None else None
        candidates = [as_utc(ts) for ts in (prior, newest_seen) if ts is not None]
        values["last_processed_at"] = max(candidates) if candidates else None
    await session.execute(update(_STATE).where(_THIS_ROW).values(**values))


async def finish_full_pass(session: AsyncSession, state: Row[Any] | None, now: datetime) -> None:
    """Record a complete single-transaction full pass, superseding any pending one."""
    prior = state.last_processed_at if state is not None else None
    await session.execute(
        update(_STATE)
        .where(_THIS_ROW)
        .values(last_processed_at=_watermark(prior, now), last_reconciled_at=now, updated_at=now, **_CLEARED)
    )


async def start_pass(session: AsyncSession, *, now: datetime, rules_version: int) -> PendingPass:
    """Create a new pending pass with no committed page; the caller holds the row lock."""
    pass_id = str(uuid.uuid4())
    await session.execute(
        update(_STATE)
        .where(_THIS_ROW)
        .values(
            pass_id=pass_id,
            pass_now=now,
            pass_started_at=now,
            pass_rules_version=rules_version,
            pass_cursor=None,
            pass_batches=0,
            pass_inserted=0,
            pass_reanchored=0,
            pass_revoked=0,
            pass_notified=0,
            pass_attempts=1,
            updated_at=now,
        )
    )
    return PendingPass(pass_id, now, now, rules_version, None, 0, BadgeWriteCounts(), 1)


async def resume_pass(session: AsyncSession, pending: PendingPass, *, now: datetime) -> PendingPass:
    """Count one more attempt of ``pending``; its logical instant and cursor are kept."""
    attempts = pending.attempts + 1
    await session.execute(update(_STATE).where(_THIS_ROW).values(pass_attempts=attempts, updated_at=now))
    return PendingPass(
        pending.pass_id,
        pending.now,
        pending.started_at,
        pending.rules_version,
        pending.cursor,
        pending.batches,
        pending.counts,
        attempts,
    )


async def abandon_pass(session: AsyncSession, *, now: datetime) -> None:
    """Forget the pending pass; the pages it committed stay, as complete per-user results."""
    await session.execute(update(_STATE).where(_THIS_ROW).values(updated_at=now, **_CLEARED))


async def advance_pass(
    session: AsyncSession, pending: PendingPass, *, cursor: str, page: BadgeWriteCounts, now: datetime
) -> PendingPass:
    """Record one committed page in the transaction that writes it; return the new progress."""
    counts = add_counts(pending.counts, page)
    batches = pending.batches + 1
    await session.execute(
        update(_STATE)
        .where(_THIS_ROW)
        .values(
            pass_cursor=cursor,
            pass_batches=batches,
            pass_inserted=counts.inserted,
            pass_reanchored=counts.reanchored,
            pass_revoked=counts.revoked,
            pass_notified=counts.notified,
            updated_at=now,
        )
    )
    return PendingPass(
        pending.pass_id,
        pending.now,
        pending.started_at,
        pending.rules_version,
        cursor,
        batches,
        counts,
        pending.attempts,
    )


async def complete_owned_pass(
    session: AsyncSession, state: Row[Any] | None, pending: PendingPass, *, now: datetime
) -> None:
    """Mark a paged pass complete: schedule, watermark, and no pass pending."""
    prior = state.last_processed_at if state is not None else None
    await session.execute(
        update(_STATE)
        .where(_THIS_ROW)
        .values(
            last_processed_at=_watermark(prior, pending.started_at),
            last_reconciled_at=pending.now,
            updated_at=now,
            **_CLEARED,
        )
    )
