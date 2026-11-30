#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Arena result-history revision against live traffic, on real PostgreSQL (#14).

The revision takes its three table locks up front and waits for them at most
``_LOCK_WAIT``, below PostgreSQL's default ``deadlock_timeout``. When a request
that has read the judgments then reads the cases -- the order no lock order can
avoid -- the revision gives up first: the request completes, and the revision
fails with nothing changed. The tests drive the revision's own lock step against
the disposable schema the snapshot tests share, whose tables other connections see.
"""

from __future__ import annotations

import asyncio
from importlib import import_module
from typing import Any

import pytest
from _snapshot_pg_helpers import backend_pid, wait_until_blocked
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from shared import db_schema

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]

_migration: Any = import_module("migrations.versions.202611250001_arena_result_case_history")


def _lock_step(connection: Connection) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        _migration._lock_parent_first()


async def _locks_held(observer: AsyncConnection, pid: int) -> int:
    count = await observer.scalar(
        text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND locktype = 'relation' AND granted"), {"pid": pid}
    )
    return int(count or 0)


async def test_a_request_in_flight_finishes_and_the_revision_gives_up(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Still below the default 1 s deadlock_timeout, but wide enough for the test to
    # see both sides of the overlap before the revision gives up.
    monkeypatch.setattr(_migration, "_LOCK_WAIT", "900ms")
    async with pg_engine.connect() as request, pg_engine.connect() as migrator, pg_engine.connect() as observer:
        # The request has read the judgments; its transaction keeps that table lock.
        await request.execute(select(db_schema.arena_submission_judgments.c.id))
        request_pid = await backend_pid(request)
        pid = await backend_pid(migrator)
        await migrator.commit()
        transaction = await migrator.begin()
        revision = asyncio.create_task(migrator.run_sync(_lock_step))
        # The revision holds the cases and waits for the judgments.
        await wait_until_blocked(observer, pid)

        # The request now reads the cases and waits for the revision -- a real
        # deadlock cycle -- until the revision gives up first.
        reading = asyncio.create_task(request.execute(select(db_schema.arena_test_cases.c.id)))
        await wait_until_blocked(observer, request_pid)
        cases = (await reading).all()

        with pytest.raises(RuntimeError, match="Nothing was changed"):
            await revision
        await transaction.rollback()
        await request.commit()
        assert len(cases) == 2, "the request completed instead of being aborted as a deadlock victim"
        assert await _locks_held(observer, pid) == 0


async def test_without_traffic_the_revision_locks_and_restores_the_lock_timeout(pg_engine: AsyncEngine) -> None:
    async with pg_engine.connect() as migrator, pg_engine.connect() as observer:
        pid = await backend_pid(migrator)
        await migrator.execute(text("SET LOCAL lock_timeout = '7s'"))
        await migrator.run_sync(_lock_step)

        assert await migrator.scalar(text("SELECT current_setting('lock_timeout')")) == "7s"
        modes = await observer.execute(
            text(
                "SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                " WHERE l.pid = :pid AND l.mode = 'AccessExclusiveLock' AND l.granted"
            ),
            {"pid": pid},
        )
        assert {row.relname for row in modes} >= {
            "arena_test_cases",
            "arena_submission_judgments",
            "arena_submission_test_results",
        }
        await migrator.rollback()
