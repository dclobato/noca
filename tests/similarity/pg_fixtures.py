#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The PostgreSQL engine fixture shared by the source and worker tests.

The "try, then skip" contract is unchanged: no PostgreSQL, or a schema that is
not at head, skips the test with a reason; nothing here ever drops data.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from arena.config import settings
from arena.database import create_engine
from tests.conftest import skip_unless_schema_at_head


async def postgres_engines() -> AsyncIterator[AsyncEngine]:
    """Yield an engine bound to a real PostgreSQL database at head, or skip."""
    engine = create_engine(settings.db_url, poolclass=NullPool)
    # Never interpolate settings.db_url into output: it carries the password.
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


@pytest_asyncio.fixture
async def postgres_engine() -> AsyncIterator[AsyncEngine]:
    """A real PostgreSQL engine, or a skip."""
    async for engine in postgres_engines():
        yield engine
