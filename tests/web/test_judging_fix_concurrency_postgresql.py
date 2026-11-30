#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The fix transaction and the worker must serialize on the same judgment."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from autojudge.db.access import DatabaseAccess
from autojudge.types import JudgmentOwnershipLost
from shared.contest_events import ContestEventReasonCategory
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.problem_editor_save import lock_problem_row
from tests.web.test_contest_admin_problem_checker import _seed_language
from tests.web.test_contest_admin_problem_judgment import _make_problem
from tests.web.test_judging_data_fix import _member, _team
from tests.web.test_judging_fix_migration import _create_postgresql_schema
from web.config import settings
from web.models import Contest, SubmissionJudgment, UberAdmin
from web.services.judging_service.problem_fix import queue_problem_fix


async def _wait_for_row_lock(observer: AsyncConnection, backend_pid: int) -> None:
    """Wait until PostgreSQL confirms that the worker is blocked."""
    async with asyncio.timeout(5):
        while not await observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": backend_pid}):
            await asyncio.sleep(0.02)


async def _seed(session: AsyncSession) -> tuple[Contest, UberAdmin]:
    """Create an active contest in the isolated schema."""
    actor = UberAdmin(username="fix-owner", fullname="Owner", email_normalizado="fix-owner@example.test")
    actor.password = "TestPass1!"
    session.add(actor)
    await session.flush()
    contest = Contest(
        contest_name="Fix race",
        contest_url="http://test.example",
        login_slug="pg-fix-race",
        start_time=datetime.now(UTC) - timedelta(minutes=20),
        duration_minutes=120,
        stop_answers_after=120,
        stop_updating_scoreboard=120,
        clarifications_timeout_minutes=10,
        created_by_uberadmin_id=actor.id,
    )
    session.add(contest)
    await session.commit()
    return contest, actor


@pytest.mark.real_db
async def test_fix_waiter_cannot_publish_the_superseded_worker_verdict() -> None:
    """A worker blocked on a superseding transaction loses its claim at commit."""
    schema = f"fix_race_{uuid4().hex}"
    engine = create_async_engine(
        settings.db_url, poolclass=NullPool, connect_args={"server_settings": {"search_path": schema}}
    )
    created = False
    try:
        try:
            async with engine.begin() as connection:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
        except OSError, SQLAlchemyError:
            pytest.skip("PostgreSQL test connection or schema creation unavailable")
        async with engine.begin() as connection:
            await connection.run_sync(_create_postgresql_schema)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            contest, actor = await _seed(session)
            await _seed_language(session)
            problem = await _make_problem(session, contest)
            team = await _team(session, contest, "team")
            original = await _member(session, problem, team, JudgmentStatus.JUDGING)
            original_id = original.id
            await session.commit()

            assert await lock_problem_row(session, "contest", problem.id)
            queued = await queue_problem_fix(
                session,
                contest,
                problem,
                generation=1,
                actor=actor,
                reason_category=ContestEventReasonCategory.TEST_CASES,
                reason="Replace a broken test case.",
                confirmed_count=1,
                now=datetime.now(UTC),
            )
            async with engine.connect() as connection, engine.connect() as observer:
                pid = await connection.scalar(text("SELECT pg_backend_pid()"))
                assert isinstance(pid, int)
                worker = asyncio.create_task(
                    DatabaseAccess(connection).set_judgment_done(
                        original_id, Verdict.AC, autojudge_only=True, attempt_token=f"worker:{team.id}"
                    )
                )
                try:
                    await _wait_for_row_lock(observer, pid)
                    await session.commit()
                    with pytest.raises(JudgmentOwnershipLost):
                        await asyncio.wait_for(worker, 5)
                finally:
                    if not worker.done():
                        worker.cancel()
                        await asyncio.gather(worker, return_exceptions=True)

            successor_status = await session.scalar(
                select(SubmissionJudgment.status).where(SubmissionJudgment.id == queued.replacements[0][1])
            )
            assert successor_status == JudgmentStatus.QUEUED
            assert original.status == JudgmentStatus.SUPERSEDED
            assert original.attempt_token is None
    finally:
        if created:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()
