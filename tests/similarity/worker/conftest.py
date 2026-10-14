#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Fixtures of the worker tests that need PostgreSQL."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from shared.db_schema.language import languages
from tests.similarity.arena_source.world import World
from tests.similarity.pg_fixtures import postgres_engine

__all__ = ["postgres_engine", "worker_world"]

REAL_LANGUAGE = "python3"


async def _ensure_real_language(engine: AsyncEngine) -> None:
    """Make sure the engine's real ``python3`` language row exists.

    It is shared reference data: it is created only when missing and is never
    deleted by cleanup, because other tests and the running application use it.
    """
    async with engine.begin() as connection:
        existing = (await connection.execute(select(languages.c.id).where(languages.c.id == REAL_LANGUAGE))).first()
        if existing is not None:
            return
        await connection.execute(
            pg_insert(languages)
            .values(
                id=REAL_LANGUAGE,
                name="Python 3",
                icon="python",
                compile_image="noca/judge-python3:compile",
                run_image="noca/judge-python3:run",
                compile_cmd=["true"],
                run_cmd=["python3", "main.py"],
                source_filename="main.py",
                artifact_path="/sandbox/main.py",
                artifact_is_source=True,
                compile_timeout_s=10.0,
                active=True,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )


@pytest_asyncio.fixture
async def worker_world(postgres_engine: AsyncEngine) -> AsyncIterator[World]:
    """A committed Arena world whose submissions use the engine's real language id.

    Unlike the source tests, this fixture does not patch the supported-language
    set: the real engine, the fake Dolos and the real publication check agree
    on ``python3``, exactly as in production.
    """
    await _ensure_real_language(postgres_engine)
    world = World(postgres_engine)
    try:
        await world.start()
        world.python = REAL_LANGUAGE
        yield world
    finally:
        await world.cleanup()
