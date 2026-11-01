#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real row-lock races between durable checkpoints and operational holds."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import MetaData, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from autojudge.db import DatabaseAccess
from autojudge.types import JudgmentOwnershipLost
from shared.db_schema import judge_dispatches, submission_judgment_audit, submission_judgments
from shared.enumerations import JudgmentStatus
from web.config import settings


@pytest_asyncio.fixture
async def progress_engine() -> AsyncIterator[AsyncEngine]:
    """Use production table definitions in a disposable schema, without unrelated foreign keys.

    This needs neither migrations on the application database nor seeded users:
    only the recovery tables and real PostgreSQL locking participate in the race.
    """
    schema = f"test_judge_progress_{uuid.uuid4().hex}"
    engine = create_async_engine(
        settings.db_url,
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": schema}},
    )
    created = False
    try:
        try:
            async with engine.begin() as connection:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                created = True
                for source in (submission_judgments, submission_judgment_audit, judge_dispatches):
                    table = source.to_metadata(MetaData())
                    for constraint in tuple(table.foreign_key_constraints):
                        table.constraints.remove(constraint)
                    await connection.run_sync(partial(table.create, checkfirst=True))
                await connection.execute(
                    submission_judgments.insert().values(
                        id="judgment",
                        submission_id="submission",
                        status=JudgmentStatus.JUDGING,
                        attempt_token="last",
                        operational_attempt_count=2,
                        last_progress_at=datetime.now(UTC) - timedelta(hours=1),
                    )
                )
        except OSError as exc:
            pytest.skip(f"PostgreSQL is unavailable: {type(exc).__name__}")
        yield engine
    finally:
        if created:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def _wait_for_lock(holder: AsyncConnection, waiter_pid: int) -> None:
    """Confirm that the other backend is blocked on the holder, rather than merely scheduled late."""

    async def blocked() -> None:
        while not await holder.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": waiter_pid}):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(blocked(), timeout=5)


async def _hold(db: DatabaseAccess) -> bool:
    """Recover the exhausted attempt using its durable inactivity threshold."""
    return await db._hold_if_last_attempt_ended(
        "judgment", max_requeues=1, contest_start_time=None, stale_after_seconds=600
    )


@pytest.mark.real_db
async def test_checkpoint_winning_the_row_lock_prevents_a_stale_hold(progress_engine: AsyncEngine) -> None:
    """Recovery rechecks committed progress after waiting for the checkpoint's lock."""
    async with progress_engine.connect() as first, progress_engine.connect() as second:
        await first.execute(
            select(submission_judgments).where(submission_judgments.c.id == "judgment").with_for_update()
        )
        pid = await second.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        recovery = asyncio.create_task(_hold(DatabaseAccess(second)))
        try:
            await _wait_for_lock(first, pid)
            await DatabaseAccess(first).refresh_judgment_progress("judgment", "last")
            assert not await recovery
        finally:
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)
        row = (await first.execute(select(submission_judgments))).mappings().one()
        assert (row["held_at"], row["attempt_token"]) == (None, "last")


@pytest.mark.real_db
async def test_hold_winning_the_row_lock_rejects_the_old_checkpoint(
    progress_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkpoint waiting behind a hold cannot renew the token the hold revoked."""
    async with progress_engine.connect() as first, progress_engine.connect() as second:
        db = DatabaseAccess(first)
        original = db._hold_row
        holding = asyncio.Event()
        release = asyncio.Event()

        async def paused_hold(*args: Any, **kwargs: Any) -> None:
            await original(*args, **kwargs)
            holding.set()
            await release.wait()

        monkeypatch.setattr(db, "_hold_row", paused_hold)
        pid = await second.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        recovery = asyncio.create_task(_hold(db))
        await asyncio.wait_for(holding.wait(), timeout=5)
        checkpoint = asyncio.create_task(DatabaseAccess(second).refresh_judgment_progress("judgment", "last"))
        try:
            await _wait_for_lock(first, pid)
            release.set()
            assert await recovery
            with pytest.raises(JudgmentOwnershipLost):
                await checkpoint
        finally:
            release.set()
            recovery.cancel()
            checkpoint.cancel()
            await asyncio.gather(recovery, checkpoint, return_exceptions=True)
