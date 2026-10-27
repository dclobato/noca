#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The owned badge cycle on a real PostgreSQL, over a committed private schema (#323).

A paged full pass runs with ``REPEATABLE READ`` steps and session temporary
tables, one commit per page, and gives the single-transaction ledger. A cycle
skips while another connection holds the cycle lock and never releases a lock
it didn't take; after a cycle ends, successfully or not, the lock is free.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shared.db_schema.arena import arena_badge_cycle_state, arena_user_badges
from shared.db_schema.arena.arena_badge_cycle_state import BADGE_PASS_COLUMNS
from shared.services import arena_badge_cycle, arena_badge_reconcile
from shared.services.arena_badge_cycle import CycleOutcome, CycleRequest, run_badge_cycle
from tests.shared.badge_committed_schema import (  # noqa: F401
    CommittedSchema,
    accepted_submission,
    committed_badge_engine,
    pooled_engine,
    private_cycle_lock,
    seed,
)
from tests.shared.badge_pg_world import assert_single_pass_changes_nothing

pytestmark = [pytest.mark.asyncio]

_JUDGED = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _JUDGED + timedelta(hours=2)
_USERS = 3
_TRY = text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")


async def _world(engine: AsyncEngine) -> None:
    async def build(session: AsyncSession) -> None:
        for index in range(_USERS):
            await accepted_submission(session, _JUDGED + timedelta(minutes=index))

    await seed(engine, build)


async def _ledger(engine: AsyncEngine) -> set[tuple[str, str, str]]:
    async with AsyncSession(engine) as session:
        rows = await session.execute(
            select(arena_user_badges.c.user_id, arena_user_badges.c.badge, arena_user_badges.c.submission_id)
        )
        return set(rows.tuples())


async def _lock_is_free(engine: AsyncEngine, key: str) -> bool:
    async with engine.connect() as probe:
        free = bool((await probe.execute(_TRY, {"key": key})).scalar())
        if free:
            await probe.execute(_UNLOCK, {"key": key})
        await probe.commit()
        return free


async def test_a_paged_full_pass_commits_each_page_and_matches_one_transaction(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = committed_badge_engine.engine
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)
    await _world(engine)
    pooled = pooled_engine(committed_badge_engine.schema)
    try:
        result = await run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW)
        assert await _lock_is_free(engine, private_cycle_lock), (
            "the cycle unlocked before returning its connection to the pool"
        )
    finally:
        await pooled.dispose()
    assert (result.outcome, result.pages, result.restages, result.retries) == (
        CycleOutcome.FULL_COMPLETED,
        _USERS,
        0,
        0,
    )
    paged = await _ledger(engine)
    assert len(paged) == result.inserted > 0
    state = await assert_single_pass_changes_nothing(engine, _NOW)
    assert len(state["arena_notifications"]) == _USERS, "one announcement per user, kept as the paged pass wrote it"
    assert await _ledger(engine) == paged
    async with AsyncSession(engine) as check:
        state = (await check.execute(select(arena_badge_cycle_state))).mappings().one()
    assert all(state[name] is None for name in BADGE_PASS_COLUMNS)
    assert await _lock_is_free(engine, private_cycle_lock), "the cycle released its lock"


async def test_a_cycle_skips_while_another_connection_holds_the_lock(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    private_cycle_lock: str,  # noqa: F811
) -> None:
    engine = committed_badge_engine.engine
    key = private_cycle_lock
    await _world(engine)
    async with engine.connect() as holder:
        assert (await holder.execute(_TRY, {"key": key})).scalar() is True
        await holder.commit()
        result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
        assert result.outcome is CycleOutcome.SKIPPED
        assert await _ledger(engine) == set()
        still = (await holder.execute(_UNLOCK, {"key": key})).scalar()
        await holder.commit()
    assert still is True, "the skipped cycle never released a lock it didn't take"
    assert (await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)).outcome is CycleOutcome.FULL_COMPLETED


async def test_a_failed_cycle_releases_the_lock_and_the_next_one_resumes(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = committed_badge_engine.engine
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)
    await _world(engine)
    real = arena_badge_cycle.reconcile_page
    calls = 0

    async def fails_on_the_second(session: AsyncSession, page: list[str]) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected failure")
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", fails_on_the_second)
    pooled = pooled_engine(committed_badge_engine.schema)
    try:
        with pytest.raises(RuntimeError, match="injected failure"):
            await run_badge_cycle(pooled, CycleRequest.FORCE_FULL, now=_NOW)
        assert await _lock_is_free(engine, private_cycle_lock), (
            "a failed cycle releases its lock before pooling its connection"
        )
    finally:
        await pooled.dispose()

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", real)
    resumed = await run_badge_cycle(engine, CycleRequest.SCHEDULED, now=_NOW + timedelta(minutes=5))
    assert (resumed.outcome, resumed.pages) == (CycleOutcome.FULL_COMPLETED, _USERS - 1)
    assert await _lock_is_free(engine, private_cycle_lock)
