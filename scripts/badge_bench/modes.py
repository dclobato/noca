#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The runner's two ways of running a full pass (#323).

:func:`run_single` is the caller-commits pass in one transaction, the #321/#322
cost reference. :func:`run_owned` is one forced full pass through
``run_badge_cycle``, which is what the rating worker runs: the cycle takes its
own connection from the engine, holds the cycle lock across its commits, and
commits the pass one page at a time. An owned pass is measured three ways:

* ``api_elapsed`` -- the wall time of the ``run_badge_cycle`` call, as a caller
  sees it: the connection checkout, every transaction, the work between them,
  and the return of the connection to the pool;
* ``pass_total`` -- the sum of the cycle's physical transactions, from
  :mod:`badge_bench.transactions`, rolled-back attempts included;
* ``longest_transaction`` -- the longest committed one, beside the cycle's own
  ``longest_transaction_seconds``, which leaves out the lock and the release.

``write_counts`` are what this cycle committed: the counts each committed page
transaction advanced the pass by, which must add up to the cycle's own totals
less what the pass had committed before this cycle. A write a rolled-back
attempt made is never counted; the stage timer's writer totals, which include
such attempts, are kept as ``attempted_write_counts``.

A cycle that does not complete a full pass is a failed run: ``SKIPPED`` means the
lock was held, which on a fresh clone points at a leak.
"""

from __future__ import annotations

import dataclasses
import importlib
import time
from datetime import datetime
from typing import Any

from .metrics import SqlStats
from .steps import PAGE_EMPTY
from .transactions import COUNTERS, TransactionLog, summarize


async def run_single(engine: Any, badges: Any, now: datetime, stats: SqlStats) -> dict[str, Any]:
    """Run the caller-commits pass in one transaction; return what it inserted and its times."""
    from sqlalchemy.ext.asyncio import AsyncSession

    pass_started = time.perf_counter()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        inserted = await badges.compute_badge_awards(session, full_reconcile=True, now=now)
        commit_started = time.perf_counter()
        await session.commit()
        committed = time.perf_counter()
    first_statement = stats.first_statement_at or pass_started
    return {
        "inserted": inserted,
        "seconds": {
            "pass_total": round(committed - pass_started, 4),
            "compute": round(commit_started - pass_started, 4),
            "commit": round(committed - commit_started, 4),
            "transaction": round(committed - first_statement, 4),
        },
    }


async def run_owned(engine: Any, log: TransactionLog, now: datetime) -> dict[str, Any]:
    """Run one forced cycle on ``engine``, ``log`` attached and its steps installed; return its measurements.

    Raises:
        RuntimeError: When the cycle didn't complete a full pass, or its committed
            counts disagree with the cycle's own.
    """
    cycle = importlib.import_module("shared.services.arena_badge_cycle")
    started = time.perf_counter()
    result = await cycle.run_badge_cycle(engine, cycle.CycleRequest.FORCE_FULL, now=now)
    api_elapsed = time.perf_counter() - started
    if result.outcome is not cycle.CycleOutcome.FULL_COMPLETED:
        raise RuntimeError(f"the owned cycle did not complete a full pass: {result.outcome}")
    pass_counts = dataclasses.asdict(result.counts)
    before = log.claim_counts or dict.fromkeys(COUNTERS, 0)
    expected = {name: pass_counts[name] - before[name] for name in COUNTERS}
    if log.committed != expected or log.committed["inserted"] != result.inserted:
        raise RuntimeError(
            f"committed page counts {log.committed} disagree with the cycle's {expected} (inserted {result.inserted})"
        )
    totals = summarize(log.records)
    by_step = totals["by_step"]

    def step_seconds(*steps: str) -> float:
        return round(sum(by_step.get(step, {}).get("seconds", 0.0) for step in steps), 4)

    return {
        "inserted": result.inserted,
        "write_counts": dict(log.committed),
        "cycle": {
            "outcome": str(result.outcome),
            "pages": result.pages,
            "restages": result.restages,
            "retries": result.retries,
            "pass_counts": pass_counts,
            "resumed_from_counts": before,
            "longest_transaction_seconds": round(result.longest_transaction_seconds, 4),
        },
        "seconds": {
            "api_elapsed": round(api_elapsed, 4),
            "pass_total": round(totals["seconds"], 4),
            "longest_transaction": round(totals["longest_committed"], 4),
            "staging": step_seconds("staging"),
            "pages": step_seconds("page", PAGE_EMPTY),
            "release": round((log.release or {}).get("seconds", 0.0), 4),
            "outside_transactions": round(api_elapsed - totals["seconds"], 4),
        },
        "release": log.release,
        "transactions": totals,
    }


async def pending_after(engine: Any) -> str | None:
    """Return the pass id still pending after the cycle, or ``None``; read outside the measurements."""
    from sqlalchemy import text

    async with engine.connect() as conn:
        return await conn.scalar(text("SELECT pass_id FROM arena_badge_cycle_state"))
