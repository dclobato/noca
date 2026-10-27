#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The owned cycle's physical transactions on a real PostgreSQL (#323, P5-F1).

Over the committed private schema and its private cycle lock: the lock, the
drops and the unlock are three transactions, each with the isolation level in
effect when it began, and the release envelope is reported apart. When the
unlock fails after the drops committed, the drops stay a committed transaction
and the unlock has its own outcome; the connection is discarded, so the lock is
free afterwards.
"""

from __future__ import annotations

import importlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from scripts.badge_bench import steps
from scripts.badge_bench.metrics import SqlStats
from scripts.badge_bench.modes import run_owned
from scripts.badge_bench.steps import PAGE_EMPTY, REBOUND
from scripts.badge_bench.transactions import TransactionLog
from shared.services import arena_badge_cycle_connection
from tests.shared.badge_committed_schema import (  # noqa: F401
    CommittedSchema,
    accepted_submission,
    committed_badge_engine,
    private_cycle_lock,
    seed,
)

pytestmark = [pytest.mark.asyncio]

_NOW = datetime(2026, 6, 22, 14, tzinfo=UTC)
_TRY = text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")


@pytest_asyncio.fixture
async def logged(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, TransactionLog]]:
    """One committed accepted submission, then a log attached as the runner attaches it."""
    engine = committed_badge_engine.engine

    async def build(session: AsyncSession) -> None:
        await accepted_submission(session)

    await seed(engine, build)
    for module_name, name in REBOUND:
        module = importlib.import_module(module_name)
        monkeypatch.setattr(module, name, getattr(module, name))
    stats = SqlStats()
    log = TransactionLog(stats)
    steps.install(log)
    stats.attach(engine.sync_engine)
    log.attach(engine.sync_engine)
    try:
        yield engine, log
    finally:
        log.detach()
        stats.detach(engine.sync_engine)


async def _lock_is_free(engine: AsyncEngine, key: str) -> bool:
    async with engine.connect() as probe:
        free = bool((await probe.execute(_TRY, {"key": key})).scalar())
        if free:
            await probe.execute(_UNLOCK, {"key": key})
        await probe.commit()
        return free


def _by_step(log: TransactionLog) -> dict[str, dict]:
    return {record["step"]: record for record in log.records}


async def test_the_lock_drops_and_unlock_are_three_transactions(logged: tuple[AsyncEngine, TransactionLog]) -> None:
    engine, log = logged
    measured = await run_owned(engine, log, _NOW)
    steps_seen = [record["step"] for record in log.records]
    assert steps_seen == [
        "lock",
        "claim",
        "staging",
        "page",
        PAGE_EMPTY,
        "completion",
        "release_drop",
        "release_unlock",
    ]
    assert all((record["outcome"], record["end"]) == ("commit", "commit") for record in log.records)
    isolation = {record["step"]: record["isolation"] for record in log.records}
    assert isolation == {
        "lock": "READ COMMITTED",
        "claim": "READ COMMITTED",
        "staging": "REPEATABLE READ",
        "page": "REPEATABLE READ",
        PAGE_EMPTY: "REPEATABLE READ",
        "completion": "READ COMMITTED",
        "release_drop": "READ COMMITTED",
        "release_unlock": "READ COMMITTED",
    }
    by_step = _by_step(log)
    assert by_step["lock"]["statements"] == 1 and by_step["release_unlock"]["statements"] == 1
    assert by_step["release_drop"]["statements"] >= 1
    release = measured["release"]
    assert release["result"] == "returned"
    inside = by_step["release_drop"]["seconds"] + by_step["release_unlock"]["seconds"]
    assert release["seconds"] >= inside, "the envelope encloses both, and the return to the pool"
    assert measured["transactions"]["count"] == len(steps_seen), "the envelope is not a transaction"


async def test_an_unlock_failing_after_the_drops_committed_has_its_own_outcome(
    logged: tuple[AsyncEngine, TransactionLog],
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, log = logged
    failing = text("SELECT 1 / 0 WHERE CAST(:key AS text) IS NOT NULL")  # division_by_zero, SQLSTATE 22012
    monkeypatch.setattr(arena_badge_cycle_connection, "_UNLOCK", failing)
    measured = await run_owned(engine, log, _NOW)  # a release fault never replaces the cycle's result
    drop, unlock = log.records[-2], log.records[-1]
    assert (drop["step"], drop["outcome"], drop["end"]) == ("release_drop", "commit", "commit")
    assert (unlock["step"], unlock["outcome"]) == ("release_unlock", "error:22012")
    assert unlock["end"] == "invalidate", "the failed transaction ended with its discarded connection"
    assert measured["release"]["result"] == "error:22012"
    assert measured["transactions"]["rolled_back"] == 1
    assert await _lock_is_free(engine, private_cycle_lock), "the connection was discarded, and the lock with it"
