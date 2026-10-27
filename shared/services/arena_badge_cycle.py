#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""One badge cycle that owns its transactions and commits a full pass page by page (#323).

:func:`run_badge_cycle` is the rating loop's entry point. It pins one connection
(``arena_badge_cycle_connection``), holds the cycle lock on it for the whole cycle,
and runs every transaction itself. Nothing is ever committed on a caller's
session: ``compute_badge_awards`` remains the single-transaction API for callers
that commit themselves.

Mode, decided under the state row lock:

1. A pending pass with the current ``BADGE_RULES_VERSION`` is resumed, even when
   startup forces a full pass.
2. A pending pass with another version is abandoned -- its committed pages stay,
   as complete per-user results -- and a new pass starts.
3. With none pending, a full pass starts when forced or due; otherwise the cycle
   runs the incremental pass, in one ``READ COMMITTED`` transaction.

A full pass is a sequence of transactions on the pinned connection:

* claim (``READ COMMITTED``): create or adopt the pending pass;
* stage (``REPEATABLE READ``): build every staged input and the population from
  one snapshot, with the pass's logical ``now``, as session temporary tables;
* one transaction per page (``REPEATABLE READ``): check the pass is still this
  one, derive and write the page (``reconcile_page``), advance the cursor and the
  counts, and commit -- the page's effects and its progress together;
* complete (``READ COMMITTED``): set the schedule and the watermark and clear the
  pass.

Recovery. A page that fails with a serialization failure, a deadlock or a
foreign-key violation is rolled back and redone with a fresh snapshot, at most
:data:`PAGE_ATTEMPTS` times. A page whose staged rows name a deleted anchor
(``StaleBadgePage``) is rolled back and the pass restages, at most
:data:`RESTAGES` times per cycle. Past either bound, or on any other error or
cancellation, the cycle raises with its committed progress kept, and the next
cycle resumes from the cursor.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from shared.services.arena_badge_cycle_connection import Isolation, in_step, pinned_connection
from shared.services.arena_badge_pass_state import (
    PendingPass,
    abandon_pass,
    advance_pass,
    complete_owned_pass,
    is_full_pass_due,
    load_state_for_update,
    pending_pass,
    resume_pass,
    start_pass,
)
from shared.services.arena_badge_population import build_pass_population
from shared.services.arena_badge_reconcile import StaleBadgePage, next_user_page, reconcile_page
from shared.services.arena_badge_temporary import TemporaryLifetime
from shared.services.arena_badge_writer import BadgeWriteCounts
from shared.services.arena_badges import BADGE_RULES_VERSION, compute_badge_awards

__all__ = [
    "PAGE_ATTEMPTS",
    "RESTAGES",
    "BadgeCycleError",
    "CycleOutcome",
    "CycleRequest",
    "CycleResult",
    "run_badge_cycle",
]

_LOGGER = logging.getLogger(__name__)

#: Attempts of one page before the cycle gives up and leaves it to the next cycle.
PAGE_ATTEMPTS = 3
#: Restages one cycle may run after finding a deleted anchor.
RESTAGES = 2
#: Committed pages between progress log lines.
PROGRESS_EVERY = 10

# SQLSTATEs a page is retried on, with a fresh snapshot.
_RETRYABLE = frozenset({"40001", "40P01", "23503"})  # serialization failure, deadlock, foreign-key violation


class CycleRequest(StrEnum):
    """What the caller asks of a cycle."""

    SCHEDULED = "scheduled"
    FORCE_FULL = "force-full"


class CycleOutcome(StrEnum):
    """What a cycle did."""

    SKIPPED = "skipped"
    INCREMENTAL = "incremental"
    FULL_COMPLETED = "full-completed"


class BadgeCycleError(RuntimeError):
    """A full pass stopped before completing; its committed pages and cursor are kept."""


@dataclass(frozen=True)
class CycleResult:
    """The outcome of one cycle.

    Attributes:
        outcome: Skipped (another cycle holds the lock), incremental, or a full
            pass completed.
        inserted: Badge rows inserted by this cycle.
        counts: For a full pass, the pass's totals across every attempt.
        pages: Pages committed by this cycle.
        restages: Restages this cycle ran.
        retries: Page attempts this cycle repeated.
        longest_transaction_seconds: The longest transaction this cycle committed:
            the claim, then the incremental or the staging, pages (including
            restages) and completion. A transaction that failed and was rolled
            back is not counted. This is not the cycle's elapsed time: the
            completion log reports the full pass from staging to completion,
            which leaves out the lock, the claim and the release, and the
            incremental path logs no elapsed time. A caller that needs the
            cycle's end-to-end time measures the call itself.
    """

    outcome: CycleOutcome
    inserted: int = 0
    counts: BadgeWriteCounts = BadgeWriteCounts()
    pages: int = 0
    restages: int = 0
    retries: int = 0
    longest_transaction_seconds: float = 0.0


@dataclass
class _Run:
    """Per-cycle bookkeeping of a full pass."""

    pending: PendingPass
    inserted: int = 0
    pages: int = 0
    restages: int = 0
    retries: int = 0
    longest: float = 0.0


def _retryable(error: DBAPIError) -> bool:
    return getattr(error.orig, "sqlstate", None) in _RETRYABLE


async def _timed[T](run: _Run, step: Awaitable[T]) -> T:
    """Await one committed step and keep the longest duration."""
    start = time.perf_counter()
    result = await step
    run.longest = max(run.longest, time.perf_counter() - start)
    return result


async def run_badge_cycle(
    engine: AsyncEngine,
    request: CycleRequest = CycleRequest.SCHEDULED,
    *,
    reconcile_interval_seconds: int = 86400,
    lookback_seconds: int = 600,
    now: datetime | None = None,
) -> CycleResult:
    """Run one badge cycle that owns its connection and transactions.

    Args:
        engine: The engine to take the cycle's pinned connection from.
        request: ``FORCE_FULL`` for the startup cycle when asked to compute on
            startup; otherwise the schedule decides.
        reconcile_interval_seconds: Minimum age of the last full pass before
            another is due.
        lookback_seconds: Overlap applied to the incremental watermark.
        now: Injected current time, for deterministic tests. A resumed pass keeps
            its own logical instant.

    Returns:
        What the cycle did.

    Raises:
        BadgeCycleError: When a full pass stops before completing.
    """
    now = now or datetime.now(UTC)
    async with pinned_connection(engine) as connection:
        if connection is None:
            _LOGGER.info("Badge cycle skipped: another cycle holds the lock")
            return CycleResult(CycleOutcome.SKIPPED)
        started = time.perf_counter()
        claim = await in_step(connection, Isolation.READ_COMMITTED, _claim(request, now, reconcile_interval_seconds))
        claimed = time.perf_counter() - started
        if claim is None:
            started = time.perf_counter()
            inserted = await in_step(
                connection,
                Isolation.READ_COMMITTED,
                lambda session: compute_badge_awards(
                    session, full_reconcile=False, lookback_seconds=lookback_seconds, now=now
                ),
            )
            longest = max(claimed, time.perf_counter() - started)
            return CycleResult(CycleOutcome.INCREMENTAL, inserted=inserted, longest_transaction_seconds=longest)
        return await _full_pass(connection, _Run(claim, longest=claimed), now)


def _claim(
    request: CycleRequest, now: datetime, interval_seconds: int
) -> Callable[[AsyncSession], Awaitable[PendingPass | None]]:
    """Return the claim step: the pass this cycle runs, or ``None`` for an incremental."""

    async def claim(session: AsyncSession) -> PendingPass | None:
        state = await load_state_for_update(session, now)
        pending = pending_pass(state)
        if pending is not None and pending.rules_version == BADGE_RULES_VERSION:
            resumed = await resume_pass(session, pending, now=now)
            _LOGGER.info(
                "Badge full pass %s resumed: attempt %d, logical now %s, after %s, rules v%d",
                resumed.pass_id,
                resumed.attempts,
                resumed.now.isoformat(),
                resumed.cursor or "the start",
                resumed.rules_version,
            )
            return resumed
        if pending is not None:
            _LOGGER.warning(
                "Badge full pass %s abandoned: created with rules v%d, now v%d; its %d committed pages stay",
                pending.pass_id,
                pending.rules_version,
                BADGE_RULES_VERSION,
                pending.batches,
            )
            await abandon_pass(session, now=now)
        elif request is not CycleRequest.FORCE_FULL and not is_full_pass_due(state, now, interval_seconds):
            return None
        started = await start_pass(session, now=now, rules_version=BADGE_RULES_VERSION)
        _LOGGER.info(
            "Badge full pass %s started: logical now %s, rules v%d",
            started.pass_id,
            started.now.isoformat(),
            BADGE_RULES_VERSION,
        )
        return started

    return claim


async def _full_pass(connection: AsyncConnection, run: _Run, now: datetime) -> CycleResult:
    """Stage, commit every remaining page, and complete the pass."""
    began = time.perf_counter()
    try:
        await _stage(connection, run)
        while await _next_page(connection, run, now):
            if run.pages % PROGRESS_EVERY == 0:
                _LOGGER.info(
                    "Badge full pass %s: %d pages this cycle, %d in all, after %s",
                    run.pending.pass_id,
                    run.pages,
                    run.pending.batches,
                    run.pending.cursor,
                )
        await _timed(run, in_step(connection, Isolation.READ_COMMITTED, _complete(run.pending, now)))
    except BaseException as error:
        _LOGGER.error(
            "Badge full pass %s stopped after %d pages this cycle (%s); %d pages committed, resumes after %s",
            run.pending.pass_id,
            run.pages,
            type(error).__name__,
            run.pending.batches,
            run.pending.cursor or "the start",
        )
        raise
    counts = run.pending.counts
    _LOGGER.info(
        "Badge full pass %s complete in %.1f s: %d pages (%d this cycle), %d awarded, %d re-anchored, "
        "%d revoked, %d users notified, %d restages, %d retries, longest transaction %.1f s",
        run.pending.pass_id,
        time.perf_counter() - began,
        run.pending.batches,
        run.pages,
        counts.inserted,
        counts.reanchored,
        counts.revoked,
        counts.notified,
        run.restages,
        run.retries,
        run.longest,
    )
    return CycleResult(
        CycleOutcome.FULL_COMPLETED,
        inserted=run.inserted,
        counts=counts,
        pages=run.pages,
        restages=run.restages,
        retries=run.retries,
        longest_transaction_seconds=run.longest,
    )


async def _stage(connection: AsyncConnection, run: _Run) -> None:
    """Build the pass's staged inputs and population from one snapshot."""
    pass_now = run.pending.now

    async def stage(session: AsyncSession) -> None:
        await build_pass_population(session, now=pass_now, lifetime=TemporaryLifetime.SESSION)

    start = time.perf_counter()
    await _timed(run, in_step(connection, Isolation.REPEATABLE_READ, stage))
    _LOGGER.info("Badge full pass %s staged in %.1f s", run.pending.pass_id, time.perf_counter() - start)


async def _next_page(connection: AsyncConnection, run: _Run, now: datetime) -> bool:
    """Commit the next page after the cursor; return ``False`` when none is left."""
    attempt = 1
    while True:
        try:
            committed = await _timed(run, in_step(connection, Isolation.REPEATABLE_READ, _page(run.pending, now)))
        except StaleBadgePage:
            if run.restages >= RESTAGES:
                raise BadgeCycleError(f"an anchor kept disappearing after {run.restages} restages") from None
            run.restages += 1
            _LOGGER.warning("Badge full pass %s restaging: a staged anchor is gone", run.pending.pass_id)
            await _stage(connection, run)
            continue
        except DBAPIError as error:
            if not _retryable(error) or attempt >= PAGE_ATTEMPTS:
                raise
            attempt += 1
            run.retries += 1
            _LOGGER.warning(
                "Badge full pass %s retrying a page (attempt %d): %s",
                run.pending.pass_id,
                attempt,
                getattr(error.orig, "sqlstate", None),
            )
            continue
        if committed is None:
            return False
        # Only now, after the commit, does the cycle's own bookkeeping move.
        run.pending, inserted = committed
        run.inserted += inserted
        run.pages += 1
        return True


def _page(pending: PendingPass, now: datetime) -> Callable[[AsyncSession], Awaitable[tuple[PendingPass, int] | None]]:
    """Return one page's transaction: the advanced pass and rows inserted, or ``None`` when none is left."""

    async def page(session: AsyncSession) -> tuple[PendingPass, int] | None:
        state = await load_state_for_update(session, now)
        current = pending_pass(state)
        if current is None or current.pass_id != pending.pass_id:
            raise BadgeCycleError(f"badge pass {pending.pass_id} was superseded")
        users = await next_user_page(session, current.cursor)
        if not users:
            return None
        result = await reconcile_page(session, users)
        advanced = await advance_pass(session, current, cursor=users[-1], page=result.counts, now=now)
        return advanced, result.counts.inserted

    return page


def _complete(pending: PendingPass, now: datetime) -> Callable[[AsyncSession], Awaitable[None]]:
    """Return the completion step: schedule, watermark, and no pass pending."""

    async def complete(session: AsyncSession) -> None:
        state = await load_state_for_update(session, now)
        current = pending_pass(state)
        if current is None or current.pass_id != pending.pass_id:
            raise BadgeCycleError(f"badge pass {pending.pass_id} was superseded")
        await complete_owned_pass(session, state, current, now=now)

    return complete
