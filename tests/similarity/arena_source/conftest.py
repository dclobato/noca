#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Fixtures for the Arena source tests.

``world`` runs a test twice: on the throwaway SQLite database, which exists
everywhere, and on PostgreSQL, where locks, isolation and foreign keys are
real. ``pg_world`` is PostgreSQL only, for what SQLite cannot show. Both follow
the "try, then skip" contract of the other PostgreSQL tests.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine

from similarity.arena_source import ArenaSimilaritySource, validation
from tests.similarity.arena_source.world import World
from tests.similarity.pg_fixtures import postgres_engine, postgres_engines

# ``postgres_engine`` is re-exported on purpose: pytest finds fixtures by name here.
__all__ = ["postgres_engine"]
_postgres_engine = postgres_engines


async def _world(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    world = World(engine)
    try:
        await world.start()
        monkeypatch.setattr(validation, "SUPPORTED_LANGUAGE_IDS", frozenset({world.python, world.java}))
        yield world
    finally:
        await world.cleanup()


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def world(
    request: pytest.FixtureRequest, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[World]:
    """A committed Arena world on each supported database."""
    if request.param == "sqlite":
        async for item in _world(engine, monkeypatch):
            yield item
        return
    async for postgres in _postgres_engine():
        async for item in _world(postgres, monkeypatch):
            yield item


@pytest_asyncio.fixture
async def pg_world(postgres_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """A committed Arena world on PostgreSQL."""
    async for item in _world(postgres_engine, monkeypatch):
        yield item


@pytest.fixture
def source(world: World) -> ArenaSimilaritySource:
    """The Arena source bound to the world's database."""
    return ArenaSimilaritySource(world.engine)


@pytest.fixture
def pg_source(pg_world: World) -> ArenaSimilaritySource:
    """The Arena source bound to PostgreSQL."""
    return ArenaSimilaritySource(pg_world.engine)
