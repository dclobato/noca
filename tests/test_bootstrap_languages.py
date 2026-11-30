#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Existing registries receive GNU commands through the real seed sync."""

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from scripts import bootstrap_languages as bootstrap
from shared.db_schema import languages
from shared.language_registry import default_language_seed_rows, registry_from_rows


@pytest.mark.asyncio
async def test_bootstrap_updates_existing_commands_and_is_repeatable(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Update old ISO commands and persist the same GNU commands on a second run."""
    rows = default_language_seed_rows()
    old_rows = [dict(row) for row in rows if row["id"] in {"gcc-c17", "gcc-cpp23"}]
    for row in old_rows:
        row["compile_cmd"] = [
            arg.replace("-std=gnu17", "-std=c17").replace("-std=gnu++23", "-std=c++23") for arg in row["compile_cmd"]
        ]
    async with engine.begin() as connection:
        await connection.execute(insert(languages), old_rows)

    # Only redirect the engine; settings are inert test values from conftest.
    def isolated_engine(_url: str, **_kwargs: object) -> AsyncEngine:
        """Keep the real bootstrap transaction on the test database."""
        return engine

    monkeypatch.setattr(bootstrap, "create_async_engine", isolated_engine)
    first = await bootstrap.bootstrap_languages()
    assert first == (len(rows) - 2, 2, 0)
    async with engine.connect() as connection:
        stored = [dict(row) for row in (await connection.execute(select(languages))).mappings()]
    registry = registry_from_rows(stored)
    for row in rows:
        assert registry[str(row["id"])].compile_cmd == row["compile_cmd"]

    assert await bootstrap.bootstrap_languages() == (0, len(rows), 0)
    async with engine.connect() as connection:
        repeated = [dict(row) for row in (await connection.execute(select(languages))).mappings()]
    # updated_at changes on every sync; seeded configuration stays identical.
    for expected in rows:
        actual = next(row for row in repeated if row["id"] == expected["id"])
        assert {key: actual[key] for key in expected} == expected
