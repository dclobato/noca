#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Judge diagnostics retention on real PostgreSQL (#358).

SQLite has no advisory locks, no ``FOR UPDATE SKIP LOCKED`` and no concurrent
writers, so the replica lock, the owner-row lock shared with
``open_judge_dispatch``, and the recheck under that lock are exercised here.
Assertions look only at this test's own owners: the shared test database may
hold other expired rows, which a pass is allowed to prune.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from arena.config import settings
from arena.database import create_engine
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from arena.models.arena_users import ArenaUser
from shared.db_schema import (
    arena_problems,
    arena_submission_judgments,
    arena_submissions,
    arena_users,
    judge_case_attempts,
    judge_dispatches,
)
from shared.enumerations import JudgmentStatus, ProblemValidatorType
from shared.services.judge_diagnostics_reaper import prune_judge_diagnostics_cycle
from shared.services.judge_diagnostics_retention import RetentionDomain, prune_expired_batch
from tests.conftest import skip_unless_schema_at_head
from web.models.language import Language

pytestmark = pytest.mark.asyncio

DOMAIN = RetentionDomain.ARENA
LOCK_KEY = "noca:judge-diagnostics-retention:arena"


class _Seed:
    """Commits Arena judgments with dispatch history and removes them afterwards."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.factory = async_sessionmaker(engine, expire_on_commit=False)
        self.cutoff = datetime.now(UTC) - timedelta(days=90)
        self.ids: dict[str, str] = {}
        self.judgments: list[str] = []

    async def base(self) -> None:
        suffix = uuid.uuid4().hex[:8]
        async with self.factory() as session:
            language = Language(
                id=f"retention-{suffix}",
                name="Python",
                icon="python",
                compile_image="c",
                run_image="r",
                compile_cmd=["true"],
                run_cmd=["true"],
                source_filename="main.py",
                artifact_path="/sandbox/main.py",
                artifact_is_source=True,
                compile_timeout_s=10.0,
                active=True,
            )
            user = ArenaUser(nome="Retention", email_normalizado=f"retention-{suffix}@test.example.com")
            user.password = "Senha@Forte1!"
            session.add_all([language, user])
            await session.flush()
            problem = ArenaProblem(
                arena_number=2_000_000_000 + int(suffix[:6], 16) % 1_000_000,
                title=f"Retention {suffix}",
                owner_id=user.id,
                problem_statement="<p>x</p>",
                validator_type=ProblemValidatorType.STANDARD,
            )
            session.add(problem)
            await session.flush()
            submission = ArenaSubmission(
                user_id=user.id,
                problem_id=problem.id,
                language_id=language.id,
                source_code="print(1)",
                source_hash="0" * 64,
                source_size_bytes=8,
            )
            session.add(submission)
            await session.commit()
            self.ids = {"language": language.id, "user": user.id, "problem": problem.id, "submission": submission.id}

    async def judgment(self, *, days_ago: float = 100, status: JudgmentStatus = JudgmentStatus.DONE) -> str:
        """Commit one judgment with one ``completed`` dispatch and two case rows."""
        async with self.factory() as session:
            judgment = ArenaSubmissionJudgment(submission_id=self.ids["submission"], status=status.value)
            session.add(judgment)
            await session.flush()
            await add_dispatch(session, str(judgment.id), days_ago=days_ago)
            await session.commit()
        self.judgments.append(str(judgment.id))
        return str(judgment.id)

    async def history(self, judgment_id: str) -> tuple[int, int]:
        async with self.factory() as session:
            dispatches = select(judge_dispatches.c.id).where(judge_dispatches.c.arena_judgment_id == judgment_id)
            return (
                int(await session.scalar(select(func.count()).select_from(dispatches.subquery())) or 0),
                int(
                    await session.scalar(
                        select(func.count())
                        .select_from(judge_case_attempts)
                        .where(judge_case_attempts.c.dispatch_id.in_(dispatches))
                    )
                    or 0
                ),
            )

    async def cleanup(self) -> None:
        if not self.ids:
            return
        async with self.engine.begin() as conn:
            await conn.execute(delete(arena_submissions).where(arena_submissions.c.id == self.ids["submission"]))
            await conn.execute(delete(arena_problems).where(arena_problems.c.id == self.ids["problem"]))
            await conn.execute(delete(arena_users).where(arena_users.c.id == self.ids["user"]))
            await conn.execute(delete(Language.__table__).where(Language.__table__.c.id == self.ids["language"]))


async def add_dispatch(session: AsyncSession, judgment_id: str, *, days_ago: float) -> None:
    """Insert a ``completed`` dispatch ``days_ago`` before now with two case rows."""
    dispatch_id = str(uuid.uuid4())
    dispatched_at = datetime.now(UTC) - timedelta(days=days_ago)
    await session.execute(
        insert(judge_dispatches).values(
            id=dispatch_id,
            arena_judgment_id=judgment_id,
            judge_mode="standard",
            attempt_token=f"retention:{dispatch_id}",
            requeue_count=0,
            queued_at=dispatched_at,
            queued_at_source="created",
            dispatched_at=dispatched_at,
            finished_at=dispatched_at + timedelta(seconds=5),
            state="completed",
        )
    )
    for ordinal in (1, 2):
        await session.execute(
            insert(judge_case_attempts).values(
                id=str(uuid.uuid4()),
                dispatch_id=dispatch_id,
                test_case_ordinal=ordinal,
                attempt_number=1,
                started_at=dispatched_at,
                finished_at=dispatched_at,
                duration_ms=1,
            )
        )


@pytest_asyncio.fixture
async def seed() -> AsyncIterator[_Seed]:
    """Yield a seeder bound to the PostgreSQL test database, or skip without one."""
    engine = create_engine(settings.db_url, poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    seeder = _Seed(engine)
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise unwrapped errors here
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        await skip_unless_schema_at_head(connection, safe_url)
        await connection.close()
        await seeder.base()
        yield seeder
    finally:
        try:
            await seeder.cleanup()
        finally:
            await engine.dispose()


async def _cycle(seed: _Seed, *, batch_size: int = 200) -> None:
    await prune_judge_diagnostics_cycle(
        seed.factory, retention_days=90, domains=[DOMAIN], stop_event=asyncio.Event(), batch_size=batch_size
    )


@pytest.mark.real_db
async def test_expired_owners_lose_dispatches_and_cases_and_recent_ones_keep_them(seed: _Seed) -> None:
    expired = await seed.judgment(days_ago=100)
    recent = await seed.judgment(days_ago=5)

    await _cycle(seed)

    assert await seed.history(expired) == (0, 0)
    assert await seed.history(recent) == (1, 2)


@pytest.mark.real_db
async def test_another_replica_holding_the_domain_lock_makes_the_batch_stand_down(seed: _Seed) -> None:
    expired = await seed.judgment(days_ago=100)
    async with seed.engine.connect() as holder:
        await holder.begin()
        await holder.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": LOCK_KEY})
        async with seed.factory() as session:
            batch = await prune_expired_batch(session, domain=DOMAIN, cutoff=seed.cutoff)
            await session.commit()
        await holder.rollback()

    assert batch.lock_refused is True
    assert await seed.history(expired) == (1, 2)


@pytest.mark.real_db
async def test_owners_locked_by_a_worker_are_skipped_and_the_cursor_moves_past_them(seed: _Seed) -> None:
    owners = sorted([await seed.judgment(days_ago=100) for _ in range(4)])
    locked, free = owners[:2], owners[2:]
    async with seed.engine.connect() as worker:
        await worker.begin()
        await worker.execute(
            select(arena_submission_judgments.c.id).where(arena_submission_judgments.c.id.in_(locked)).with_for_update()
        )
        await asyncio.wait_for(_cycle(seed, batch_size=2), timeout=30)
        await worker.rollback()

    for owner_id in locked:
        assert await seed.history(owner_id) == (1, 2)
    for owner_id in free:
        assert await seed.history(owner_id) == (0, 0)


@pytest.mark.real_db
async def test_a_dispatch_opened_under_the_owner_lock_survives_with_the_old_history(seed: _Seed) -> None:
    owner_id = await seed.judgment(days_ago=100)
    async with seed.factory() as worker:
        # What open_judge_dispatch does: lock the owner row, then insert the dispatch.
        await worker.execute(
            select(arena_submission_judgments.c.id).where(arena_submission_judgments.c.id == owner_id).with_for_update()
        )
        await add_dispatch(worker, owner_id, days_ago=0)
        async with seed.factory() as session:
            await prune_expired_batch(session, domain=DOMAIN, cutoff=seed.cutoff)
            await session.commit()
        await worker.commit()

    assert await seed.history(owner_id) == (2, 4)


class _InterleavingSession:
    """Delegates to a session, running ``hook`` just before its second ``scalars`` call.

    ``prune_expired_batch`` issues the candidate select, then the owner-row
    lock; the hook commits a new dispatch exactly between the two.
    """

    def __init__(self, session: AsyncSession, hook: Callable[[], Awaitable[None]]) -> None:
        self._session = session
        self._hook = hook
        self._calls = 0

    async def scalars(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        self._calls += 1
        if self._calls == 2:
            await self._hook()
        return await self._session.scalars(statement, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


@pytest.mark.real_db
async def test_a_dispatch_committed_after_selection_is_seen_by_the_recheck_under_the_lock(seed: _Seed) -> None:
    owner_id = await seed.judgment(days_ago=100)

    async def redispatch() -> None:
        async with seed.factory() as other:
            await add_dispatch(other, owner_id, days_ago=0)
            await other.commit()

    async with seed.factory() as session:
        batch = await prune_expired_batch(
            _InterleavingSession(session, redispatch),  # type: ignore[arg-type]
            domain=DOMAIN,
            cutoff=seed.cutoff,
        )
        await session.commit()

    assert batch.candidates_examined >= 1
    assert await seed.history(owner_id) == (2, 4)
