#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Periodic retention loop for the judge diagnostics history (#358).

Each HTTP runtime prunes the owners it produces, like the security-event
reaper: Web prunes Contest judgments and solution-test runs (solution tests
belong to Contest problems), Arena prunes Arena judgments. A Web-only or
Arena-only deployment therefore still bounds its own history, and replicas of
one runtime are kept apart by the per-domain advisory lock taken in
:mod:`shared.services.judge_diagnostics_retention`. The module imports nothing
from ``web`` or ``arena``.

Every batch commits on its own. Right after a Contest batch commits, the
report generation of each affected contest rotates, so a cached
``submissions-history.pdf`` never keeps showing deleted dispatches, and a later
failing batch cannot skip the invalidation of an earlier one.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.services.contest_report_cache import invalidate_contest_report_cache
from shared.services.judge_diagnostics_retention import OWNER_BATCH_SIZE, RetentionDomain, prune_expired_batch

__all__ = [
    "PruneTotals",
    "prune_judge_diagnostics_cycle",
    "run_judge_diagnostics_reaper",
    "start_judge_diagnostics_reaper",
]


@dataclass
class PruneTotals:
    """Rows one pruning cycle deleted across its domains."""

    owners: int = 0
    dispatches: int = 0
    case_rows: int = 0


async def prune_judge_diagnostics_cycle(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    retention_days: int,
    domains: Sequence[RetentionDomain],
    stop_event: asyncio.Event,
    valkey: Any = None,
    batch_size: int = OWNER_BATCH_SIZE,
    now: datetime | None = None,
) -> PruneTotals:
    """Prune every expired owner of ``domains``, one committed batch at a time.

    A domain's pass ends when a batch examines fewer than ``batch_size``
    candidates (never on the number deleted, so a full page of skipped owners
    moves the cursor on), when another replica holds the domain lock, or when
    ``stop_event`` is set.

    Args:
        session_factory: Async session factory; each batch gets a fresh session.
        retention_days: Days of history to keep after an owner's last dispatch.
        domains: Owner domains this runtime is responsible for.
        stop_event: Stops the cycle between batches.
        valkey: Valkey client used to rotate Contest report generations.
        batch_size: Owners examined per batch.
        now: Reference time; defaults to the current time.

    Returns:
        The rows deleted.
    """
    totals = PruneTotals()
    if retention_days <= 0:
        return totals
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    for domain in domains:
        after: str | None = None
        while not stop_event.is_set():
            async with session_factory() as session:
                batch = await prune_expired_batch(session, domain=domain, cutoff=cutoff, limit=batch_size, after=after)
                await session.commit()
            for contest_id in batch.contest_ids:
                await invalidate_contest_report_cache(valkey, contest_id)
            totals.owners += batch.owners
            totals.dispatches += batch.dispatches
            totals.case_rows += batch.case_rows
            if batch.lock_refused or batch.candidates_examined < batch_size:
                break
            after = batch.last_candidate
    return totals


async def run_judge_diagnostics_reaper(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    poll_interval_seconds: int,
    retention_days: int,
    domains: Sequence[RetentionDomain],
    stop_event: asyncio.Event,
    logger: logging.Logger,
    valkey: Any = None,
) -> None:
    """Run the judge diagnostics retention cycle until shutdown.

    Runs one cycle immediately, then one every ``poll_interval_seconds`` until
    ``stop_event`` is set. A failed cycle is logged and the loop carries on.

    Args:
        session_factory: Async session factory for database access.
        poll_interval_seconds: Seconds between cycles.
        retention_days: Days of history to keep after an owner's last dispatch.
        domains: Owner domains this runtime is responsible for.
        stop_event: Signals the loop to stop.
        logger: Logger for reaper activity.
        valkey: Valkey client used to rotate Contest report generations.
    """
    label = ",".join(domain.value for domain in domains)
    while not stop_event.is_set():
        try:
            totals = await prune_judge_diagnostics_cycle(
                session_factory,
                retention_days=retention_days,
                domains=domains,
                stop_event=stop_event,
                valkey=valkey,
            )
            if totals.owners > 0:
                logger.info(
                    "Judge-diagnostics reaper deleted the history of %s owner(s) (%s dispatch(es), %s case row(s)) "
                    "older than %s day(s) for %s",
                    totals.owners,
                    totals.dispatches,
                    totals.case_rows,
                    retention_days,
                    label,
                )
        except Exception:
            logger.exception("Judge-diagnostics reaper cycle failed")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=poll_interval_seconds)
        except TimeoutError:
            continue


def start_judge_diagnostics_reaper(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    poll_interval_seconds: int,
    retention_days: int,
    domains: Sequence[RetentionDomain],
    stop_event: asyncio.Event,
    logger: logging.Logger,
    valkey: Any = None,
) -> asyncio.Task[None] | None:
    """Start the retention loop from an application lifespan, or log that it is off.

    Args:
        session_factory: Async session factory for database access.
        poll_interval_seconds: Seconds between cycles.
        retention_days: Days of history to keep; ``0`` disables the loop.
        domains: Owner domains this runtime is responsible for.
        stop_event: Signals the loop to stop at shutdown.
        logger: Logger for reaper activity.
        valkey: Valkey client used to rotate Contest report generations.

    Returns:
        The running task, or ``None`` when retention is disabled.
    """
    if retention_days <= 0:
        logger.warning("- Judge-diagnostics reaper disabled (retention=0)")
        return None
    task = asyncio.create_task(
        run_judge_diagnostics_reaper(
            session_factory,
            poll_interval_seconds=poll_interval_seconds,
            retention_days=retention_days,
            domains=domains,
            stop_event=stop_event,
            logger=logger,
            valkey=valkey,
        ),
        name="judge-diagnostics-reaper",
    )
    logger.info(
        "- Judge-diagnostics reaper started (interval=%ss, retention=%sd, domains=%s)",
        poll_interval_seconds,
        retention_days,
        ",".join(domain.value for domain in domains),
    )
    return task
