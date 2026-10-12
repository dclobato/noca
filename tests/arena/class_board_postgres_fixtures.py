#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Fixtures of the class notice board tests that need a real PostgreSQL.

Row and advisory locks are what these tests are about, and SQLite has neither.
The fixtures run against the ``test`` database of ``tests/conftest.py`` and skip
when it is unavailable or not migrated to head. A test module uses them by
importing ``postgres_engine_fixture`` and ``world_fixture`` into its namespace;
the fixtures themselves are named ``postgres_engine`` and ``world``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import NullPool

import arena.models  # noqa: F401
from arena.config import settings
from arena.database import create_engine
from arena.models.arena_users import ArenaUser
from shared.db_schema.arena import (
    arena_class_announcement_recipients,
    arena_class_announcements,
    arena_classes,
    arena_username_reservations,
    arena_users,
)
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import TODAY, enroll, make_class
from tests.conftest import skip_unless_schema_at_head

#: How long a transaction is given to prove it is waiting on a lock.
WAIT = 0.75


@pytest_asyncio.fixture(name="postgres_engine")
async def postgres_engine_fixture() -> AsyncIterator[AsyncEngine]:
    """Yield an engine bound to a real PostgreSQL database, or skip."""
    engine = create_engine(settings.db_url, poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise their own unwrapped errors
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        await skip_unless_schema_at_head(connection, safe_url)
        await connection.close()
        yield engine
    finally:
        await engine.dispose()


class World:
    """One committed class with its teacher, an admin and helpers to add students."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.user_ids: list[str] = []
        self.usernames: list[str] = []
        self.class_ids: list[str] = []
        self.teacher: ArenaUser
        self.admin: ArenaUser
        self.class_id: str

    def session(self) -> AsyncSession:
        """Open an independent session, as a separate request would."""
        return AsyncSession(bind=self.engine, expire_on_commit=False)

    async def user(self, session: AsyncSession, role: ArenaRole = ArenaRole.ARENA_USER) -> ArenaUser:
        """Add a user to ``session`` and remember it for cleanup."""
        tag = uuid.uuid4().hex[:12]
        user = ArenaUser(
            nome=f"Board {tag}",
            username=f"board-{tag}",
            email_normalizado=f"board-{tag}@test.example",
            password_hash="x",
            role=role,
            ativo=True,
            email_confirmado=True,
        )
        session.add(user)
        await session.flush()
        self.user_ids.append(user.id)
        self.usernames.append(user.username)
        return user

    async def students(self, count: int, *, enrolled: bool) -> list[ArenaUser]:
        """Commit ``count`` students, optionally enrolled in the class."""
        async with self.session() as session:
            created = [await self.user(session) for _ in range(count)]
            if enrolled:
                await enroll(session, self.teacher, self.class_id, *created)
            await session.commit()
        return created

    async def pairs(self) -> list[tuple[str, str]]:
        """Return every committed (notice, user) recipient pair of the class."""
        recipients, notices = arena_class_announcement_recipients, arena_class_announcements
        async with self.session() as session:
            rows = await session.execute(
                select(recipients.c.announcement_id, recipients.c.user_id)
                .join(notices, notices.c.id == recipients.c.announcement_id)
                .where(notices.c.class_id == self.class_id)
            )
            return [(row[0], row[1]) for row in rows]

    async def notice_ids(self) -> list[str]:
        """Return the committed notice ids of the class."""
        async with self.session() as session:
            table = arena_class_announcements
            return list(await session.scalars(select(table.c.id).where(table.c.class_id == self.class_id)))


@pytest_asyncio.fixture(name="world")
async def world_fixture(postgres_engine: AsyncEngine) -> AsyncIterator[World]:
    """Commit a class to work on and remove everything it created afterwards."""
    world = World(postgres_engine)
    async with world.session() as session:
        world.teacher = await world.user(session, ArenaRole.ARENA_JUDGE)
        world.admin = await world.user(session, ArenaRole.ARENA_ADMIN)
        world.class_id = await make_class(session, world.teacher, finishes_on=TODAY + timedelta(days=30))
        world.class_ids.append(world.class_id)
        await session.commit()
    try:
        yield world
    finally:
        async with world.session() as session:
            await session.execute(delete(arena_classes).where(arena_classes.c.id.in_(world.class_ids)))
            # Account deletion reserves the handle of the account it erases. Only the
            # handles this fixture generated are released, never anyone else's.
            await session.execute(
                delete(arena_username_reservations).where(arena_username_reservations.c.username.in_(world.usernames))
            )
            await session.execute(delete(arena_users).where(arena_users.c.id.in_(world.user_ids)))
            await session.commit()


async def waits_for(first: AsyncSession, second: Awaitable[Any]) -> Any:
    """Assert ``second`` blocks until ``first`` commits, then return its result."""
    pending = asyncio.ensure_future(second)
    await asyncio.sleep(WAIT)
    assert not pending.done(), "the second transaction did not wait for the class lock"
    await first.commit()
    return await asyncio.wait_for(pending, timeout=10)
