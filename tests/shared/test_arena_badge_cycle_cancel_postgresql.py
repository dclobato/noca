#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Cancellation and cleanup faults of the paged badge cycle on a real PostgreSQL (#323, Phase 4).

Cancellation: a cycle cancelled while staging, or inside a page after its writes
and before its commit, keeps exactly its committed pages; the lock is free, and
a new executor resumes the pass and completes it without a duplicate.

Cleanup faults, each on an engine that pools one connection, probed from an
independent connection: an unlock that reports no lock, a step that times out, a
rollback that fails, and a second cancellation while the tidying is interrupted
-- in every case the connection is discarded, never pooled with the lock, and the
pooled engine still serves the next cycle. (The acquisition and final-return
faults are in ``test_arena_badge_cycle_release_postgresql``.)
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from shared.services import arena_badge_cycle, arena_badge_cycle_connection, arena_badge_reconcile
from shared.services.arena_badge_cycle import CycleOutcome, CycleRequest, run_badge_cycle
from tests.shared.badge_committed_schema import (  # noqa: F401
    CommittedSchema,
    committed_badge_engine,
    pooled_engine,
    private_cycle_lock,
    seed,
)
from tests.shared.badge_pg_world import badge_rows, cycle_state, new_problem, new_user, notifications, submit

pytestmark = [pytest.mark.asyncio]

_T0 = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _T0 + timedelta(days=3)
_USERS = 3
_TRY = text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")


@pytest_asyncio.fixture
async def world(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, AsyncEngine, list[str]]]:
    """Commit three solvers; yield (probe engine, pooled engine, users), one user per page."""
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)

    async def build(session: AsyncSession) -> list[str]:
        ids = []
        for index in range(_USERS):
            user = await new_user(session)
            await submit(session, user, await new_problem(session, user), _T0 + timedelta(minutes=index))
            ids.append(user)
        return sorted(ids)

    users = await seed(committed_badge_engine.engine, build)
    pooled = pooled_engine(committed_badge_engine.schema)
    try:
        yield committed_badge_engine.engine, pooled, users  # type: ignore[misc]
    finally:
        await pooled.dispose()


async def _lock_is_free(engine: AsyncEngine, key: str) -> bool:
    async with engine.connect() as probe:
        free = bool((await probe.execute(_TRY, {"key": key})).scalar())
        if free:
            await probe.execute(_UNLOCK, {"key": key})
        await probe.commit()
        return free


async def _cancel_when(event: asyncio.Event, cycle: asyncio.Task[Any]) -> None:
    await asyncio.wait_for(event.wait(), timeout=30)
    cycle.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cycle


async def _resume_completes(engine: AsyncEngine, users: list[str]) -> None:
    """A new executor resumes the pending pass, completes it, and publishes each user once."""
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW + timedelta(minutes=5))
    assert result.outcome is CycleOutcome.FULL_COMPLETED
    assert result.counts.notified == _USERS, "the pass's totals span its attempts"
    assert (await notifications(engine)) == Counter(dict.fromkeys(users, 1)), "no page was published twice"
    assert all([await badge_rows(engine, user) for user in users]), "every user was published"
    state = await cycle_state(engine)
    assert state["pass_id"] is None and state["last_reconciled_at"] == _NOW, "the schedule counts from the pass"


async def test_a_cycle_cancelled_while_staging_is_resumed_by_the_next_executor(
    world: tuple[AsyncEngine, AsyncEngine, list[str]],
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, pooled, users = world
    inside = asyncio.Event()

    async def stuck(session: AsyncSession, **kwargs: Any) -> None:
        inside.set()
        await asyncio.Event().wait()

    real = arena_badge_cycle.build_pass_population
    monkeypatch.setattr(arena_badge_cycle, "build_pass_population", stuck)
    await _cancel_when(inside, asyncio.create_task(run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW)))
    assert await _lock_is_free(probe, private_cycle_lock)
    state = await cycle_state(probe)
    assert (state["pass_cursor"], state["pass_batches"], state["pass_attempts"]) == (None, 0, 1), "claimed, unstaged"

    monkeypatch.setattr(arena_badge_cycle, "build_pass_population", real)
    await _resume_completes(pooled, users)


async def test_a_cycle_cancelled_inside_a_page_keeps_only_its_committed_pages(
    world: tuple[AsyncEngine, AsyncEngine, list[str]],
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, pooled, users = world
    real = arena_badge_cycle.reconcile_page
    inside = asyncio.Event()

    async def stuck_after_writing(session: AsyncSession, page: list[str]) -> Any:
        result = await real(session, page)
        if page == [users[1]]:
            inside.set()  # the page's writes are done, its commit hasn't happened
            await asyncio.Event().wait()
        return result

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", stuck_after_writing)
    await _cancel_when(inside, asyncio.create_task(run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW)))
    assert await _lock_is_free(probe, private_cycle_lock)
    state = await cycle_state(probe)
    assert (state["pass_cursor"], state["pass_batches"]) == (users[0], 1), "the open page was rolled back"
    assert await badge_rows(probe, users[1]) == {}
    assert (await notifications(probe)) == Counter({users[0]: 1})

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", real)
    await _resume_completes(pooled, users)


async def _completes_and_discards(probe: AsyncEngine, pooled: AsyncEngine, key: str) -> None:
    """A cycle completes despite a release fault; its connection is never pooled with the lock."""
    result = await run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW)
    assert result.outcome is CycleOutcome.FULL_COMPLETED, "a release fault never replaces the result"
    assert await _lock_is_free(probe, key), "the connection was discarded, its lock with it"


async def test_an_unlock_that_finds_no_lock_discards_the_connection(
    world: tuple[AsyncEngine, AsyncEngine, list[str]],
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, pooled, _ = world
    # The unlock asks for another key, so it reports that it released nothing.
    real_unlock = arena_badge_cycle_connection._UNLOCK
    monkeypatch.setattr(
        arena_badge_cycle_connection, "_UNLOCK", text("SELECT pg_advisory_unlock(hashtextextended(:key || '.x', 0))")
    )
    await _completes_and_discards(probe, pooled, private_cycle_lock)
    # Restore only the fault: undoing every patch would also drop this test's private lock key.
    monkeypatch.setattr(arena_badge_cycle_connection, "_UNLOCK", real_unlock)
    await _completes_and_discards(probe, pooled, private_cycle_lock)


async def test_a_release_step_that_times_out_discards_the_connection(
    world: tuple[AsyncEngine, AsyncEngine, list[str]],
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, pooled, _ = world
    monkeypatch.setattr(arena_badge_cycle_connection, "RELEASE_STEP_TIMEOUT", 0.5)

    async def slow_drop(session: AsyncSession) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(arena_badge_cycle_connection, "drop_pass_population", slow_drop)
    await _completes_and_discards(probe, pooled, private_cycle_lock)


async def test_a_failed_rollback_at_release_discards_the_connection(
    world: tuple[AsyncEngine, AsyncEngine, list[str]],
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, pooled, _ = world
    real_rollback = AsyncConnection.rollback
    real_in_transaction = AsyncConnection.in_transaction
    armed = {"release": False}
    release = arena_badge_cycle_connection._release

    async def armed_release(connection: AsyncConnection, lock: Any) -> None:
        armed["release"] = True  # from here on, the release sees an open transaction it cannot roll back
        await release(connection, lock)

    def open_transaction(connection: AsyncConnection) -> bool:
        return True if armed["release"] else real_in_transaction(connection)

    async def failing_rollback(connection: AsyncConnection) -> None:
        if armed["release"]:
            armed["release"] = False
            raise RuntimeError("rollback failed")
        await real_rollback(connection)

    monkeypatch.setattr(arena_badge_cycle_connection, "_release", armed_release)
    monkeypatch.setattr(AsyncConnection, "in_transaction", open_transaction)
    monkeypatch.setattr(AsyncConnection, "rollback", failing_rollback)
    await _completes_and_discards(probe, pooled, private_cycle_lock)
    monkeypatch.setattr(arena_badge_cycle_connection, "_release", release)
    monkeypatch.setattr(AsyncConnection, "in_transaction", real_in_transaction)
    monkeypatch.setattr(AsyncConnection, "rollback", real_rollback)
    await _completes_and_discards(probe, pooled, private_cycle_lock)


async def test_a_second_cancellation_while_tidying_waits_for_the_discard(
    world: tuple[AsyncEngine, AsyncEngine, list[str]],
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, pooled, _ = world
    tidying, discarding, proceed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stuck_drop(session: AsyncSession) -> None:
        tidying.set()
        await asyncio.Event().wait()

    real_invalidate = AsyncConnection.invalidate
    real_drop = arena_badge_cycle_connection.drop_pass_population

    async def held_invalidate(connection: AsyncConnection, *args: Any, **kwargs: Any) -> None:
        discarding.set()
        await proceed.wait()
        await real_invalidate(connection, *args, **kwargs)

    monkeypatch.setattr(arena_badge_cycle_connection, "drop_pass_population", stuck_drop)
    monkeypatch.setattr(AsyncConnection, "invalidate", held_invalidate)
    cycle = asyncio.create_task(run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW))
    await asyncio.wait_for(tidying.wait(), timeout=30)
    cycle.cancel()  # the first cancellation stops the tidying
    await asyncio.wait_for(discarding.wait(), timeout=30)
    cycle.cancel()  # the second arrives while the connection is being discarded
    await asyncio.sleep(0.2)
    assert not cycle.done(), "the release waits for the discard to settle"
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cycle, timeout=30)
    assert await _lock_is_free(probe, private_cycle_lock)
    monkeypatch.setattr(arena_badge_cycle_connection, "drop_pass_population", real_drop)
    monkeypatch.setattr(AsyncConnection, "invalidate", real_invalidate)
    await _completes_and_discards(probe, pooled, private_cycle_lock)
