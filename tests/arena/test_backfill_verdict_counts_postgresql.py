#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Prove backfill waits for reopening before reading candidate snapshot state."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import NullPool
from test_arena_class_full_report_service import _make_user

from arena.config import settings
from arena.database import create_engine
from arena.models import ArenaClass, ArenaProblem, ArenaProblemSet, ArenaUser
from arena.services.arena_problem_set_reopen_service import reopen_problem_set
from scripts.arena.backfill_problem_set_verdict_counts import backfill_verdict_counts
from shared.db_schema.arena import arena_problem_set_problems, arena_problem_sets
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.services.arena_problem_set_snapshots import snapshot_problem_set
from tests.conftest import skip_unless_schema_at_head


@pytest_asyncio.fixture
async def postgres_engine() -> AsyncIterator[AsyncEngine]:
    """Use a migrated PostgreSQL test database, with bounded connection setup."""
    engine = create_engine(settings.db_url, poolclass=NullPool)
    try:
        try:
            connection = await asyncio.wait_for(engine.connect(), timeout=3)
        except Exception as exc:  # noqa: BLE001 -- optional integration database
            pytest.skip(f"PostgreSQL unavailable: {type(exc).__name__}")
        try:
            await skip_unless_schema_at_head(connection, engine.url.render_as_string(hide_password=True))
        finally:
            await connection.close()
        yield engine
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_backfill_waits_for_reopen_and_rechecks_eligibility(postgres_engine: AsyncEngine) -> None:
    """A backfill queued behind reopen must leave its cleared marker untouched."""
    now = datetime.now(UTC)
    # IDs, email, and Arena number are unique even when other PostgreSQL tests
    # seed their own fixtures concurrently under xdist.
    async with AsyncSession(postgres_engine, expire_on_commit=False) as seed:
        teacher = await _make_user(seed, role=ArenaRole.ARENA_JUDGE)
        arena_class = ArenaClass(
            name="Backfill concurrency class",
            teacher_id=teacher.id,
            starts_on=now.date() - timedelta(days=10),
            finishes_on=now.date() + timedelta(days=30),
        )
        problem = ArenaProblem(
            arena_number=1_000_000_000 + uuid.uuid4().int % 100_000_000,
            title="Backfill concurrency problem",
            owner_id=teacher.id,
            enabled=True,
            problem_statement="Echo.",
            validator_type=ProblemValidatorType.STANDARD,
        )
        seed.add_all([arena_class, problem])
        await seed.flush()
        problem_set = ArenaProblemSet(
            class_id=arena_class.id,
            name="Backfill concurrency set",
            starts_on=now - timedelta(days=5),
            deadline=now - timedelta(days=1),
        )
        seed.add(problem_set)
        await seed.flush()
        set_id, teacher_id, class_id, problem_id = problem_set.id, teacher.id, arena_class.id, problem.id
        await seed.execute(arena_problem_set_problems.insert().values(problem_set_id=set_id, problem_id=problem_id))
        await snapshot_problem_set(seed, set_id=set_id, now=now)
        await seed.execute(
            arena_problem_sets.update().where(arena_problem_sets.c.id == set_id).values(verdict_counts_frozen_at=None)
        )
        await seed.commit()
    try:
        async with AsyncSession(postgres_engine) as reopening, AsyncSession(postgres_engine) as rebuilding:
            await reopen_problem_set(
                reopening,
                actor_id=teacher_id,
                actor_role=ArenaRole.ARENA_ADMIN,
                set_id=set_id,
                new_deadline=now + timedelta(days=10),
                now=now,
            )
            pending = asyncio.create_task(backfill_verdict_counts(rebuilding, set_id=set_id))
            try:
                await asyncio.sleep(0.75)
                assert not pending.done(), "backfill must wait for the lifecycle transaction"
                await reopening.commit()
                result = await asyncio.wait_for(pending, timeout=10)
                assert result.outcomes == ()
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        async with AsyncSession(postgres_engine) as check:
            assert (
                await check.scalar(
                    select(arena_problem_sets.c.verdict_counts_frozen_at).where(arena_problem_sets.c.id == set_id)
                )
                is None
            )
    finally:
        async with AsyncSession(postgres_engine) as cleanup:
            for model, record_id in (
                (ArenaProblemSet, set_id),
                (ArenaClass, class_id),
                (ArenaProblem, problem_id),
                (ArenaUser, teacher_id),
            ):
                await cleanup.execute(delete(model).where(model.id == record_id))
            await cleanup.commit()
