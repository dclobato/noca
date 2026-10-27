#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Temporary-table lifetime and anchor protection on a real PostgreSQL (#323).

A pass that commits pages stages with ``SESSION`` lifetime, so all seven staged
tables survive the staging commit; the single-transaction pass keeps
``TRANSACTION`` lifetime, so they go with its commit. ``protect_anchors`` holds
``FOR KEY SHARE`` on every anchor until the page commits: a concurrent delete
waits, a delete committed after the page's ``REPEATABLE READ`` snapshot makes the
lock fail with a serialization error, and one committed before it leaves the
anchor missing, which raises :class:`StaleBadgePage`.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from shared.db_schema.arena import arena_submissions
from shared.services.arena_badge_population import build_pass_population
from shared.services.arena_badge_reconcile import StaleBadgePage, protect_anchors
from shared.services.arena_badge_temporary import TemporaryLifetime
from tests.shared.badge_committed_schema import (  # noqa: F401
    CommittedSchema,
    accepted_submission,
    committed_badge_engine,
    seed,
)

pytestmark = [pytest.mark.asyncio]

_JUDGED = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _JUDGED + timedelta(hours=2)
_PASS_TABLES = {
    "badge_pass_ac",
    "badge_pass_accepted",
    "badge_pass_anchor",
    "badge_pass_event_users",
    "badge_pass_members",
    "badge_pass_read_ranges",
    "badge_pass_population",
}
_TEMP_TABLES = text("SELECT relname FROM pg_class WHERE relnamespace = pg_my_temp_schema() AND relkind = 'r'")


def _session(connection: AsyncConnection) -> AsyncSession:
    """A session that joins the connection's transaction and never commits it."""
    return AsyncSession(bind=connection, join_transaction_mode="rollback_only")


@pytest.mark.parametrize(
    ("lifetime", "survivors"),
    [(TemporaryLifetime.SESSION, _PASS_TABLES), (TemporaryLifetime.TRANSACTION, set())],
)
async def test_the_staged_tables_outlive_the_staging_commit_only_with_session_lifetime(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    lifetime: TemporaryLifetime,
    survivors: set[str],
) -> None:
    await seed(committed_badge_engine.engine, accepted_submission)
    async with committed_badge_engine.engine.connect() as connection:
        async with connection.begin():
            session = _session(connection)
            await build_pass_population(session, now=_NOW, lifetime=lifetime)
            await session.close()
        assert set((await connection.execute(_TEMP_TABLES)).scalars()) == survivors
        await connection.rollback()


async def test_a_protected_anchor_cannot_be_deleted_until_the_page_commits(
    committed_badge_engine: CommittedSchema,  # noqa: F811
) -> None:
    engine = committed_badge_engine.engine
    anchor = await seed(engine, accepted_submission)
    async with engine.connect() as page, engine.connect() as deleter:
        page_transaction = await page.begin()
        session = _session(page)
        await protect_anchors(session, [anchor])
        removal = asyncio.create_task(
            deleter.execute(delete(arena_submissions).where(arena_submissions.c.id == anchor))
        )
        await asyncio.sleep(0.5)
        assert not removal.done(), "the delete waits for the page's lock"
        await session.close()
        await page_transaction.commit()
        assert (await asyncio.wait_for(removal, timeout=30)).rowcount == 1
        await deleter.commit()


async def test_a_delete_committed_after_the_page_snapshot_fails_the_lock(
    committed_badge_engine: CommittedSchema,  # noqa: F811
) -> None:
    engine = committed_badge_engine.engine
    anchor = await seed(engine, accepted_submission)
    async with engine.connect() as page:
        page = await page.execution_options(isolation_level="REPEATABLE READ")
        async with page.begin():
            await page.execute(text("SELECT 1"))  # the snapshot is taken by the first statement
            async with engine.begin() as deleter:
                await deleter.execute(delete(arena_submissions).where(arena_submissions.c.id == anchor))
            with pytest.raises(DBAPIError) as raised:
                await protect_anchors(_session(page), [anchor])
            assert getattr(raised.value.orig, "sqlstate", None) == "40001", "a serialization failure, retried by a pass"


async def test_an_anchor_deleted_before_the_page_snapshot_is_stale(
    committed_badge_engine: CommittedSchema,  # noqa: F811
) -> None:
    engine = committed_badge_engine.engine
    anchor = await seed(engine, accepted_submission)
    kept = await seed(engine, accepted_submission)
    async with engine.begin() as deleter:
        await deleter.execute(delete(arena_submissions).where(arena_submissions.c.id == anchor))
    async with engine.connect() as page:
        page = await page.execution_options(isolation_level="REPEATABLE READ")
        async with page.begin():
            with pytest.raises(StaleBadgePage):
                await protect_anchors(_session(page), [anchor, kept])
            remaining = await page.execute(select(func.count()).select_from(arena_submissions))
            assert remaining.scalar_one() == 1
