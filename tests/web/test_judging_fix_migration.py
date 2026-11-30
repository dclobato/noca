#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run the judging-fix migrations against a disposable database."""

from importlib import import_module
from uuid import uuid4

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, MetaData, create_engine, inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from shared.db_schema import metadata
from web.config import settings


def _round_trip(connection: Connection) -> None:
    """Exercise the shipped operations with real schema reflection."""
    revisions = [
        import_module("migrations.versions.202611280004_web_judging_fixes"),
        import_module("migrations.versions.202611280005_web_fix_validator_and_task"),
        import_module("migrations.versions.202611280006_web_judgment_case_history"),
    ]
    with Operations.context(MigrationContext.configure(connection)):
        for revision in reversed(revisions):
            revision.downgrade()
        assert "judging_fixes" not in inspect(connection).get_table_names()
        assert "test_case_ordinal" not in {
            row["name"] for row in inspect(connection).get_columns("submission_test_results")
        }

        for revision in revisions:
            revision.upgrade()
        inspector = inspect(connection)
        assert "judging_fixes" in inspector.get_table_names()
        assert "balloon_revoked" in {row["name"] for row in inspector.get_columns("tasks")}
        case = next(
            row
            for row in inspector.get_foreign_keys("submission_test_results")
            if row["constrained_columns"] == ["test_case_id"]
        )
        assert case["options"]["ondelete"] == "SET NULL"
        assert ["judgment_id", "test_case_ordinal"] in [
            row["column_names"] for row in inspector.get_unique_constraints("submission_test_results")
        ]


def test_judging_fix_migrations_round_trip_sqlite() -> None:
    """Preserve the rest of the schema with SQLite foreign keys enabled."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        metadata.create_all(connection)
        _round_trip(connection)


def _create_postgresql_schema(connection: Connection) -> None:
    schema = MetaData()
    for table in metadata.sorted_tables:
        replica = table.to_metadata(schema)
        for index in tuple(replica.indexes):
            if index.dialect_kwargs.get("postgresql_using") == "gin":
                replica.indexes.discard(index)
    schema.create_all(connection)


def _round_trip_postgresql(connection: Connection) -> None:
    """Verify DDL cannot leak a short lock timeout into later revisions."""
    connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
    _round_trip(connection)
    assert connection.exec_driver_sql("SHOW lock_timeout").scalar_one() == "2s"


@pytest.mark.real_db
async def test_judging_fix_migrations_round_trip_postgresql() -> None:
    """Verify actual enum, task index, foreign key, and ordinal DDL in an isolated schema."""
    schema_name = f"fix_389_{uuid4().hex}"
    engine = create_async_engine(settings.db_url, poolclass=NullPool)
    created = False
    try:
        try:
            async with engine.begin() as connection:
                await connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))
            created = True
        except OSError, SQLAlchemyError:
            pytest.skip("PostgreSQL test connection or schema creation unavailable")
        async with engine.begin() as connection:
            await connection.execute(text(f'SET LOCAL search_path TO "{schema_name}"'))
            await connection.run_sync(_create_postgresql_schema)
        async with engine.begin() as connection:
            await connection.execute(text(f'SET LOCAL search_path TO "{schema_name}"'))
            await connection.run_sync(_round_trip_postgresql)
    finally:
        if created:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema_name}" CASCADE'))
        await engine.dispose()
