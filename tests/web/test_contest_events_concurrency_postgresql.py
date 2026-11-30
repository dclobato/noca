#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Concurrent contest-level changes write exactly one contest event, on a real PostgreSQL (#391).

SQLite ignores ``FOR UPDATE``, so the serialization the contest event writers rely on
can only be shown with separate connections contending. Rows are committed and removed
again in teardown, following the suite's "try, then skip" contract.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from shared.enumerations import RoleEnum
from tests.conftest import skip_unless_schema_at_head
from web.database import create_engine
from web.models import Contest, ContestEvent, Site, UberAdmin, User
from web.services.contest_service.lifecycle_actions import (
    release_final_scoreboard,
    set_problem_set_release,
    start_contest_now,
)
from web.services.contest_user_service import update_user
from web.services.judging_service import set_chief_judge


@dataclass
class _Seed:
    suffix: str
    ended_id: str
    upcoming_id: str
    running_id: str
    uber_id: str
    judge_ids: list[str]


def _contest(suffix: str, tag: str, uber_id: str, start: datetime, duration: int) -> Contest:
    return Contest(
        contest_name=f"Events {tag} {suffix}", contest_url="http://test.example.com", login_slug=f"ce-{tag}-{suffix}",
        start_time=start, duration_minutes=duration, stop_answers_after=duration, stop_updating_scoreboard=duration,
        clarifications_timeout_minutes=10, created_by_uberadmin_id=uber_id,
    )  # fmt: skip


async def _seed(engine: AsyncEngine, suffix: str) -> _Seed:
    now = datetime.now(UTC)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        uber = UberAdmin(username=f"ua-{suffix}", fullname="UA", email_normalizado=f"ua-{suffix}@test.example.com")
        uber.password = "TestPass1!"
        session.add(uber)
        await session.flush()
        ended = _contest(suffix, "end", uber.id, now - timedelta(hours=5), 60)
        upcoming = _contest(suffix, "up", uber.id, now + timedelta(hours=5), 60)
        running = _contest(suffix, "run", uber.id, now - timedelta(minutes=30), 120)
        session.add_all([ended, upcoming, running])
        await session.flush()
        session.add(Site(sitename="Main", sitename_normalized="main", contest_id=upcoming.id))
        judges = []
        for index in range(2):
            judge = User(
                username=f"judge{index}-{suffix}", fullname=f"Judge {index}", role=RoleEnum.JUDGE,
                contest_id=running.id, created_by_uberadmin_id=uber.id,
            )  # fmt: skip
            judge.password = "TestPass1!"
            judges.append(judge)
        session.add_all(judges)
        await session.flush()
        running.chief_judge_id = judges[0].id
        await session.commit()
        return _Seed(suffix, ended.id, upcoming.id, running.id, uber.id, [judge.id for judge in judges])


async def _cleanup(engine: AsyncEngine, suffix: str) -> None:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        contests = select(Contest.id).where(Contest.login_slug.like(f"ce-%-{suffix}"))
        await session.execute(delete(ContestEvent).where(ContestEvent.contest_id.in_(contests)))
        for contest in (await session.scalars(select(Contest).where(Contest.login_slug.like(f"ce-%-{suffix}")))).all():
            contest.chief_judge_id = None
        await session.flush()
        await session.execute(delete(User).where(User.contest_id.in_(contests)))
        await session.execute(delete(Site).where(Site.contest_id.in_(contests)))
        await session.execute(delete(Contest).where(Contest.login_slug.like(f"ce-%-{suffix}")))
        await session.execute(delete(UberAdmin).where(UberAdmin.username == f"ua-{suffix}"))
        await session.commit()


@pytest_asyncio.fixture
async def seeded() -> AsyncIterator[tuple[AsyncEngine, _Seed]]:
    """Commit an ended, an upcoming and a running contest; skip when PostgreSQL is unavailable."""
    engine = create_engine(poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    suffix = uuid.uuid4().hex[:8]
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise unwrapped errors here
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        try:
            await skip_unless_schema_at_head(connection, safe_url)
        finally:
            await connection.close()
        yield engine, await _seed(engine, suffix)
    finally:
        try:
            await _cleanup(engine, suffix)
        finally:
            await engine.dispose()


Action = Callable[[AsyncSession, Contest, UberAdmin], Awaitable[object]]


async def _race(engine: AsyncEngine, seed: _Seed, contest_id: str, action: Action) -> None:
    """Run ``action`` in two transactions, the second one starting while the first holds the lock."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as first, factory() as second:
        contest_a = await first.get(Contest, contest_id)
        uber_a = await first.get(UberAdmin, seed.uber_id)
        contest_b = await second.get(Contest, contest_id)
        uber_b = await second.get(UberAdmin, seed.uber_id)
        assert contest_a is not None and uber_a is not None and contest_b is not None and uber_b is not None
        await action(first, contest_a, uber_a)  # holds the contest row lock until commit
        waiting = asyncio.create_task(action(second, contest_b, uber_b))
        await asyncio.sleep(0.3)
        assert not waiting.done(), "the second transaction must wait for the contest row lock"
        await first.commit()
        await waiting
        await second.commit()


async def _event_count(engine: AsyncEngine, contest_id: str, kind: str) -> int:
    async with async_sessionmaker(engine)() as session:
        count = await session.scalar(
            select(func.count()).where(ContestEvent.contest_id == contest_id, ContestEvent.kind == kind)
        )
        return int(count or 0)


async def test_concurrent_scoreboard_releases_write_one_event(seeded: tuple[AsyncEngine, _Seed]) -> None:
    engine, seed = seeded
    await _race(engine, seed, seed.ended_id, release_final_scoreboard)
    assert await _event_count(engine, seed.ended_id, "SCOREBOARD_RELEASED") == 1


async def test_concurrent_problem_set_releases_write_one_event(seeded: tuple[AsyncEngine, _Seed]) -> None:
    engine, seed = seeded

    async def publish(session: AsyncSession, contest: Contest, actor: UberAdmin) -> object:
        return await set_problem_set_release(session, contest, actor, release=True)

    await _race(engine, seed, seed.ended_id, publish)
    assert await _event_count(engine, seed.ended_id, "PROBLEM_SET_RELEASED") == 1


async def test_concurrent_start_now_writes_one_event(seeded: tuple[AsyncEngine, _Seed]) -> None:
    engine, seed = seeded
    await _race(engine, seed, seed.upcoming_id, start_contest_now)
    assert await _event_count(engine, seed.upcoming_id, "CONTEST_STARTED_EARLY") == 1


async def test_concurrent_chief_judge_assignments_write_one_event(seeded: tuple[AsyncEngine, _Seed]) -> None:
    engine, seed = seeded

    async def assign(session: AsyncSession, contest: Contest, actor: UberAdmin) -> object:
        return await set_chief_judge(session, contest, seed.judge_ids[1], actor)

    await _race(engine, seed, seed.running_id, assign)
    assert await _event_count(engine, seed.running_id, "CHIEF_JUDGE_CHANGED") == 1


async def test_concurrent_duplicate_user_edits_write_one_event(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """Two identical renames: the second re-reads the renamed row under the lock and changes nothing."""
    engine, seed = seeded
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def rename(session: AsyncSession) -> None:
        contest = await session.get(Contest, seed.running_id)
        actor = await session.get(UberAdmin, seed.uber_id)
        user = await session.get(User, seed.judge_ids[1])
        assert contest is not None and actor is not None and user is not None
        await update_user(session, contest, user, actor=actor, fullname="Renamed Judge", role=RoleEnum.JUDGE)

    async with factory() as first, factory() as second:
        await asyncio.gather(rename(first), rename(second))
    assert await _event_count(engine, seed.running_id, "USER_UPDATED") == 1
