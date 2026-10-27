#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A single-transaction badge cycle waits for the cycle lock (#323).

A cycle that commits pages holds the advisory lock at session level across its
commits. ``compute_badge_awards`` takes the same lock for its transaction, so it
waits while any other connection holds it, and runs once it is released.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from arena.config import settings
from shared.services.arena_badges import compute_badge_awards
from tests.shared.badge_committed_schema import private_cycle_lock  # noqa: F401
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401

pytestmark = [pytest.mark.asyncio]

_NOW = datetime(2026, 6, 22, 12, tzinfo=UTC)
_LOCK = text("SELECT pg_advisory_lock(hashtextextended(:key, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")


@pytest_asyncio.fixture
async def holder() -> AsyncIterator[AsyncConnection]:
    """Yield a second connection, outside the test's schema and transaction."""
    engine = create_async_engine(settings.db_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()


async def test_a_single_transaction_cycle_waits_for_the_cycle_lock(
    postgres_badge_session: AsyncSession,  # noqa: F811
    holder: AsyncConnection,
    private_cycle_lock: str,  # noqa: F811
) -> None:
    key = private_cycle_lock
    await holder.execute(_LOCK, {"key": key})
    await holder.commit()  # a session-level lock outlives the transaction that took it
    try:
        cycle = asyncio.create_task(compute_badge_awards(postgres_badge_session, full_reconcile=True, now=_NOW))
        await asyncio.sleep(0.5)
        assert not cycle.done(), "the cycle runs only once the lock is free"
    finally:
        released = (await holder.execute(_UNLOCK, {"key": key})).scalar()
        await holder.commit()
    assert released is True
    assert await asyncio.wait_for(cycle, timeout=30) == 0
