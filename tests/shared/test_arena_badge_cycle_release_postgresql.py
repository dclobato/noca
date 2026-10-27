#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Faults while a badge cycle takes or returns its pinned connection (#323, P3-F1/F2).

Each test runs the cycle on an engine that pools one connection, as production
pools, injects one fault, and probes the cycle lock from an independent
connection. A connection whose backend may still hold the lock must never go back
to the pool, and a release fault must never replace the cycle's own outcome.

* The lock is granted but the commit after it fails, or is cancelled: the
  acquisition never finished, so the connection is discarded.
* The final return to the pool fails, or is cancelled: the connection is
  discarded, and the cycle's result, exception or cancellation stands.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from shared.services import arena_badge_cycle
from shared.services.arena_badge_cycle import CycleOutcome, CycleRequest, run_badge_cycle
from tests.shared.badge_committed_schema import (  # noqa: F401
    CommittedSchema,
    accepted_submission,
    committed_badge_engine,
    pooled_engine,
    private_cycle_lock,
    seed,
)

pytestmark = [pytest.mark.asyncio]

_NOW = datetime(2026, 6, 22, 14, tzinfo=UTC)
_TRY = text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")


class _Fault:
    """A one-shot fault on the next call of an ``AsyncConnection`` method once armed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
        self.armed = False
        self.reached = asyncio.Event()
        self.action: Callable[[], Any] | None = None
        real = getattr(AsyncConnection, method)
        fault = self

        async def wrapper(connection: AsyncConnection, *args: Any, **kwargs: Any) -> Any:
            if fault.armed:
                fault.armed = False
                fault.reached.set()
                assert fault.action is not None
                await fault.action()
            return await real(connection, *args, **kwargs)

        monkeypatch.setattr(AsyncConnection, method, wrapper)

    def raise_once(self, error: Exception) -> None:
        async def action() -> None:
            raise error

        self.action, self.armed = action, True

    def hang_once(self) -> None:
        async def action() -> None:
            await asyncio.Event().wait()

        self.action, self.armed = action, True

    def pause_once(self) -> asyncio.Event:
        """Hold the next call until the returned event is set, then let it run."""
        proceed = asyncio.Event()

        async def action() -> None:
            await proceed.wait()

        self.action, self.armed = action, True
        return proceed


@pytest_asyncio.fixture
async def pooled(committed_badge_engine: CommittedSchema) -> AsyncIterator[AsyncEngine]:  # noqa: F811
    async def build(session: AsyncSession) -> None:
        await accepted_submission(session)

    await seed(committed_badge_engine.engine, build)
    engine = pooled_engine(committed_badge_engine.schema)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _lock_is_free(engine: AsyncEngine, key: str) -> bool:
    """Probe the lock from a connection outside the pooled engine."""
    async with engine.connect() as probe:
        free = bool((await probe.execute(_TRY, {"key": key})).scalar())
        if free:
            await probe.execute(_UNLOCK, {"key": key})
        await probe.commit()
        return free


async def _next_cycle_completes(engine: AsyncEngine) -> None:
    """The pooled engine still serves a cycle that takes the lock and completes."""
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW + timedelta(days=2))
    assert result.outcome is CycleOutcome.FULL_COMPLETED


async def test_a_lock_granted_but_not_committed_is_never_pooled(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    pooled: AsyncEngine,
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commit = _Fault(monkeypatch, "commit")
    commit.raise_once(RuntimeError("commit lost"))  # the first commit of the cycle is the lock's
    with pytest.raises(RuntimeError, match="commit lost"):
        await run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW)
    assert commit.reached.is_set()
    assert await _lock_is_free(committed_badge_engine.engine, private_cycle_lock), "the backend was discarded"
    await _next_cycle_completes(pooled)


async def test_a_cancellation_during_the_lock_commit_never_pools_the_lock(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    pooled: AsyncEngine,
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commit = _Fault(monkeypatch, "commit")
    commit.hang_once()
    cycle = asyncio.create_task(run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW))
    await asyncio.wait_for(commit.reached.wait(), timeout=30)
    cycle.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cycle
    assert await _lock_is_free(committed_badge_engine.engine, private_cycle_lock), "the backend was discarded"
    await _next_cycle_completes(pooled)


async def test_a_failed_return_to_the_pool_keeps_the_cycle_result(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    pooled: AsyncEngine,
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    close = _Fault(monkeypatch, "close")
    close.raise_once(RuntimeError("close failed"))  # the first connection close is the final return
    result = await run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW)
    assert close.reached.is_set()
    assert result.outcome is CycleOutcome.FULL_COMPLETED, "the release fault didn't replace the result"
    assert await _lock_is_free(committed_badge_engine.engine, private_cycle_lock)
    await _next_cycle_completes(pooled)


async def test_a_failed_return_to_the_pool_keeps_the_cycle_exception(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    pooled: AsyncEngine,
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_page(session: AsyncSession, page: list[str]) -> Any:
        raise LookupError("the cycle's own failure")

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", failing_page)
    close = _Fault(monkeypatch, "close")
    close.raise_once(RuntimeError("close failed"))
    with pytest.raises(LookupError, match="the cycle's own failure"):
        await run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW)
    assert close.reached.is_set()
    assert await _lock_is_free(committed_badge_engine.engine, private_cycle_lock)


async def test_a_cancellation_during_the_return_to_the_pool_discards_the_connection(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    pooled: AsyncEngine,
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    close = _Fault(monkeypatch, "close")
    close.hang_once()
    cycle = asyncio.create_task(run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW))
    await asyncio.wait_for(close.reached.wait(), timeout=30)
    cycle.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cycle
    assert await _lock_is_free(committed_badge_engine.engine, private_cycle_lock)
    await _next_cycle_completes(pooled)


async def test_a_second_cancellation_cannot_interrupt_the_discard_of_an_unknown_lock(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    pooled: AsyncEngine,
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commit = _Fault(monkeypatch, "commit")
    commit.hang_once()  # the lock is granted, its commit never returns
    invalidate = _Fault(monkeypatch, "invalidate")
    proceed = invalidate.pause_once()  # the discard of the unknown-state backend waits here
    cycle = asyncio.create_task(run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW))
    await asyncio.wait_for(commit.reached.wait(), timeout=30)
    cycle.cancel()  # the first cancellation: the acquisition never finished
    await asyncio.wait_for(invalidate.reached.wait(), timeout=30)
    cycle.cancel()  # the second, while the uncertain backend is being discarded
    await asyncio.sleep(0.2)
    assert not cycle.done(), "the release waits for the discard to settle"
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cycle, timeout=30)
    assert await _lock_is_free(committed_badge_engine.engine, private_cycle_lock), "the backend was discarded"
    await _next_cycle_completes(pooled)
