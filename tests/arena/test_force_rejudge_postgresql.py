#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Overlapping Arena force rejudges serialize on real PostgreSQL locks (#372).

SQLite ignores ``FOR UPDATE``, so only PostgreSQL proves that a second request
waits for the first and then re-reads the judgment it left behind. Each test
first confirms in ``pg_stat_activity`` that the second session is blocked on a
lock, so a passing test cannot come from the task simply not having run yet.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from arena.config import settings
from arena.database import create_engine
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from arena.models.arena_users import ArenaUser
from arena.services import admin_submission_service, rejudge_service
from arena.services.admin_submission_service import ArenaRejudgeInFlightError
from shared.db_schema import arena_problems, arena_submissions, arena_users
from shared.enumerations import JudgmentStatus, ProblemValidatorType, Verdict
from tests.conftest import skip_unless_schema_at_head
from web.models.language import Language

pytestmark = pytest.mark.asyncio

_LOCK_WAIT_SECONDS = 5.0
_FINISH_SECONDS = 10.0


class _Seed:
    """Commits one Arena submission with a single judgment and removes it afterwards."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.factory = async_sessionmaker(engine, expire_on_commit=False)
        self.ids: dict[str, str] = {}

    async def submission(self, status: JudgmentStatus) -> str:
        """Commit the submission and its judgment in ``status``; return the submission id."""
        suffix = uuid.uuid4().hex[:8]
        async with self.factory() as session:
            language = Language(
                id=f"rejudge-{suffix}",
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
            user = ArenaUser(nome="Rejudge", email_normalizado=f"rejudge-{suffix}@test.example.com")
            user.password = "Senha@Forte1!"
            session.add_all([language, user])
            await session.flush()
            problem = ArenaProblem(
                arena_number=2_000_000_000 + int(suffix[:6], 16) % 1_000_000,
                title=f"Rejudge {suffix}",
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
            await session.flush()
            verdict = Verdict.AC.value if status == JudgmentStatus.DONE else None
            session.add(
                ArenaSubmissionJudgment(
                    submission_id=submission.id,
                    status=status.value,
                    autojudge_verdict=verdict,
                    final_verdict=verdict,
                )
            )
            await session.commit()
            self.ids = {"language": language.id, "user": user.id, "problem": problem.id, "submission": submission.id}
        return submission.id

    async def statuses(self) -> list[str]:
        """Return the submission's judgment statuses, oldest first."""
        async with self.factory() as session:
            rows = await session.scalars(
                select(ArenaSubmissionJudgment.status)
                .where(ArenaSubmissionJudgment.submission_id == self.ids["submission"])
                .order_by(ArenaSubmissionJudgment.created_at)
            )
            return list(rows)

    async def cleanup(self) -> None:
        """Delete the seeded rows; judgments cascade from the submission."""
        if not self.ids:
            return
        async with self.engine.begin() as conn:
            await conn.execute(delete(arena_submissions).where(arena_submissions.c.id == self.ids["submission"]))
            await conn.execute(delete(arena_problems).where(arena_problems.c.id == self.ids["problem"]))
            await conn.execute(delete(arena_users).where(arena_users.c.id == self.ids["user"]))
            await conn.execute(delete(Language.__table__).where(Language.__table__.c.id == self.ids["language"]))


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
        yield seeder
    finally:
        try:
            await seeder.cleanup()
        finally:
            await engine.dispose()


async def _wait_until_blocked(seed: _Seed, pid: int) -> None:
    """Poll until backend ``pid`` waits on a lock, failing after a bounded wait."""
    deadline = asyncio.get_running_loop().time() + _LOCK_WAIT_SECONDS
    async with seed.engine.connect() as probe:
        while True:
            wait = await probe.scalar(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
            )
            await probe.rollback()
            if wait == "Lock":
                return
            if asyncio.get_running_loop().time() > deadline:
                pytest.fail(f"session B (pid {pid}) never waited on a lock; last wait_event_type={wait!r}")
            await asyncio.sleep(0.05)


async def _race(seed: _Seed, first: Callable[[AsyncSession], Awaitable[Any]]) -> BaseException | None:
    """Hold ``first`` open in session A, start a force rejudge in B, then commit A.

    Returns:
        The exception B's force rejudge raised, or None when it succeeded.
    """
    async with seed.factory() as session_a, seed.factory() as session_b:
        assert await first(session_a) is not None
        pid = int(await session_b.scalar(text("SELECT pg_backend_pid()")) or 0)
        second = asyncio.create_task(
            admin_submission_service.force_rejudge_arena_submission(session_b, submission_id=seed.ids["submission"])
        )
        try:
            await _wait_until_blocked(seed, pid)
            await session_a.commit()
            try:
                await asyncio.wait_for(second, timeout=_FINISH_SECONDS)
            except ArenaRejudgeInFlightError as exc:
                await session_b.rollback()
                return exc
            await session_b.commit()
            return None
        finally:
            if not second.done():
                second.cancel()


async def test_a_second_force_rejudge_waits_and_refuses_the_replacement(seed: _Seed) -> None:
    submission_id = await seed.submission(JudgmentStatus.DONE)

    async def first(session: AsyncSession) -> Any:
        return await admin_submission_service.force_rejudge_arena_submission(session, submission_id=submission_id)

    assert isinstance(await _race(seed, first), ArenaRejudgeInFlightError)
    assert await seed.statuses() == [JudgmentStatus.SUPERSEDED.value, JudgmentStatus.QUEUED.value]


async def test_a_force_rejudge_behind_a_reenqueue_refuses_the_requeued_judgment(seed: _Seed) -> None:
    submission_id = await seed.submission(JudgmentStatus.FAILED)

    async def first(session: AsyncSession) -> Any:
        return await admin_submission_service.reenqueue_failed_submission(session, submission_id=submission_id)

    assert isinstance(await _race(seed, first), ArenaRejudgeInFlightError)
    assert await seed.statuses() == [JudgmentStatus.QUEUED.value]


async def test_a_force_rejudge_behind_a_rejudge_all_refuses_its_judgment(seed: _Seed) -> None:
    """Issue #14: the bulk action and the individual one serialize on the same submission lock."""
    await seed.submission(JudgmentStatus.DONE)

    async def first(session: AsyncSession) -> Any:
        return await rejudge_service.build_rejudge_jobs(session, seed.ids["problem"])

    assert isinstance(await _race(seed, first), ArenaRejudgeInFlightError)
    assert await seed.statuses() == [JudgmentStatus.SUPERSEDED.value, JudgmentStatus.QUEUED.value]


async def test_a_rejudge_all_behind_a_force_rejudge_skips_the_requeued_submission(seed: _Seed) -> None:
    """Issue #14: a bulk request that waited on the lock re-reads the judgment queued meanwhile."""
    submission_id = await seed.submission(JudgmentStatus.DONE)
    async with seed.factory() as session_a, seed.factory() as session_b:
        await admin_submission_service.force_rejudge_arena_submission(session_a, submission_id=submission_id)
        pid = int(await session_b.scalar(text("SELECT pg_backend_pid()")) or 0)
        bulk = asyncio.create_task(rejudge_service.build_rejudge_jobs(session_b, seed.ids["problem"]))
        try:
            await _wait_until_blocked(seed, pid)
            await session_a.commit()
            result = await asyncio.wait_for(bulk, timeout=_FINISH_SECONDS)
            await session_b.commit()
        finally:
            if not bulk.done():
                bulk.cancel()

    assert (result.jobs, result.skipped_in_flight) == ([], 1)
    assert await seed.statuses() == [JudgmentStatus.SUPERSEDED.value, JudgmentStatus.QUEUED.value]
