#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run the real judge-diagnostics autovacuum migration (#358) on SQLite and PostgreSQL."""

from __future__ import annotations

from importlib import import_module
from typing import Any

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.pool import NullPool

from arena.config import settings
from arena.database import create_engine as create_async_engine
from tests.conftest import skip_unless_schema_at_head

MIGRATION = import_module("migrations.versions.202611070001_tune_judge_diagnostics_autovacuum")
EXPECTED = {f"{key}={value}" for key, value in MIGRATION.SETTINGS.items()}


def test_revision_chain() -> None:
    assert MIGRATION.revision == "202611070001"
    assert MIGRATION.down_revision == "202610300002"


def test_sqlite_upgrade_and_downgrade_are_no_ops() -> None:
    """Storage parameters are PostgreSQL-only; the real bodies must not touch SQLite."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for table in MIGRATION.TABLES:
            conn.exec_driver_sql(f"CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY)")
    for step in (MIGRATION.upgrade, MIGRATION.downgrade):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()
    with engine.connect() as conn:
        assert {row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")} == set(
            MIGRATION.TABLES
        )


def _reloptions(conn: Connection, table: str) -> set[str]:
    value = conn.execute(text("SELECT reloptions FROM pg_class WHERE relname = :t"), {"t": table}).scalar()
    return set(value or [])


def _run(conn: Connection, step: Any) -> dict[str, set[str]]:
    with Operations.context(MigrationContext.configure(conn)):
        step()
    return {table: _reloptions(conn, table) for table in MIGRATION.TABLES}


@pytest.mark.real_db
@pytest.mark.asyncio
async def test_postgresql_upgrade_sets_and_downgrade_resets_the_storage_parameters() -> None:
    """Inside a rolled-back transaction, so the test database stays at head."""
    engine = create_async_engine(settings.db_url, poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    try:
        try:
            connection: AsyncConnection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise unwrapped errors here
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        try:
            await skip_unless_schema_at_head(connection, safe_url)
            await connection.begin()
            after_downgrade = await connection.run_sync(_run, MIGRATION.downgrade)
            after_upgrade = await connection.run_sync(_run, MIGRATION.upgrade)
            await connection.rollback()
        finally:
            await connection.close()
    finally:
        await engine.dispose()

    for table in MIGRATION.TABLES:
        assert not any(option.startswith("autovacuum_") for option in after_downgrade[table]), table
        assert after_upgrade[table] >= EXPECTED, table
