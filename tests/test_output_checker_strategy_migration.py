#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Round-trip the validator strategy migration on PostgreSQL and SQLite (#382).

Both tests run the revision’s validator strategy operations against minimal
owner tables shaped like the pre-migration schema -- in a scratch schema on
PostgreSQL and a fresh file on SQLite (foreign keys on) -- so the shared test
database is never altered.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, create_engine, event, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

REVISION = "202611210001"
ROOT = Path(__file__).resolve().parents[1]

_DOMAINS = (
    ("problems", "problem_custom_validators", "problem_custom_validator"),
    ("arena_problems", "arena_problem_custom_validators", "arena_custom_validator"),
)


def _migration() -> Any:
    return import_module(f"migrations.versions.{REVISION}_output_checker_attempts")


def _owner_tables(connection: Connection, *, strategy_type: str) -> None:
    """Create the pre-migration shape of both domains and seed one row per strategy."""
    connection.exec_driver_sql("CREATE TABLE languages (id VARCHAR(64) PRIMARY KEY)")
    connection.exec_driver_sql("INSERT INTO languages VALUES ('python3')")
    for problem_table, validator_table, prefix in _DOMAINS:
        connection.exec_driver_sql(
            f"CREATE TABLE {problem_table} (id VARCHAR(36) PRIMARY KEY, validator_type {strategy_type} NOT NULL)"
        )
        connection.exec_driver_sql(
            f"CREATE TABLE {validator_table} ("
            f" problem_id VARCHAR(36) PRIMARY KEY REFERENCES {problem_table}(id) ON DELETE CASCADE,"
            " active_language_id VARCHAR(64) REFERENCES languages(id), active_source TEXT,"
            " active_state VARCHAR(16), active_validated_at TIMESTAMP,"
            " candidate_language_id VARCHAR(64) REFERENCES languages(id), candidate_source TEXT,"
            " candidate_token VARCHAR(36) UNIQUE, candidate_state VARCHAR(16), candidate_compile_log TEXT,"
            " candidate_validated_at TIMESTAMP,"
            f" CONSTRAINT ck_{prefix}_active_complete CHECK ("
            "(active_language_id IS NULL AND active_source IS NULL AND active_state IS NULL"
            " AND active_validated_at IS NULL) OR (active_language_id IS NOT NULL AND active_source IS NOT NULL"
            " AND active_state IS NOT NULL AND active_validated_at IS NOT NULL)))"
        )
        for problem_id, strategy in (("std", "standard"), ("int", "interactive"), ("chk", "checker")):
            connection.exec_driver_sql(f"INSERT INTO {problem_table} VALUES ('{problem_id}', '{strategy}')")
        # A live interactive revision and a stale row on a standard problem, both kept.
        for problem_id in ("int", "std"):
            connection.exec_driver_sql(
                f"INSERT INTO {validator_table} (problem_id, active_language_id, active_source, active_state,"
                f" active_validated_at) VALUES ('{problem_id}', 'python3', 'print(1)', 'VALID', CURRENT_TIMESTAMP)"
            )


def _exercise(connection: Connection, savepoint: Callable[[], Any], schema: str | None = None) -> None:
    """Upgrade, check backfill and constraints, then downgrade."""
    migration = _migration()
    with Operations.context(MigrationContext.configure(connection)):
        migration._add_validator_strategy()
        inspector = inspect(connection)
        for problem_table, validator_table, _prefix in _DOMAINS:
            columns = {column["name"]: column for column in inspector.get_columns(validator_table, schema=schema)}
            assert not columns["validator_type"]["nullable"]
            assert not any("_checker_" in name for name in columns)
            rows = dict(connection.exec_driver_sql(f"SELECT problem_id, validator_type FROM {validator_table}").all())
            assert rows == {"int": "interactive", "std": "standard"}

            connection.exec_driver_sql(
                f"INSERT INTO {validator_table} (problem_id, validator_type, active_language_id, active_source,"
                " active_state, active_validated_at)"
                " VALUES ('chk', 'checker', 'python3', 'src', 'VALID', CURRENT_TIMESTAMP)"
            )
            for statement in (
                # A strategy copy that disagrees with the problem.
                f"UPDATE {validator_table} SET validator_type = 'checker' WHERE problem_id = 'int'",
                # The pre-existing completeness CHECK survives the batch rebuild.
                f"UPDATE {validator_table} SET active_language_id = NULL WHERE problem_id = 'int'",
            ):
                with pytest.raises(IntegrityError), savepoint():
                    connection.exec_driver_sql(statement)

            # Deleting the problem still cascades to its validator row.
            connection.exec_driver_sql(f"DELETE FROM {problem_table} WHERE id = 'chk'")
            remaining = connection.exec_driver_sql(f"SELECT count(*) FROM {validator_table}").scalar()
            assert remaining == 2
        migration._drop_validator_strategy()
        inspector = inspect(connection)
        for problem_table, validator_table, _prefix in _DOMAINS:
            names = {column["name"] for column in inspector.get_columns(validator_table, schema=schema)}
            assert "validator_type" not in names
            assert not {name for name in names if "_checker_" in name}
            assert connection.exec_driver_sql(f"SELECT count(*) FROM {validator_table}").scalar() == 2
            indexes = {index["name"] for index in inspector.get_indexes(problem_table, schema=schema)}
            assert not {name for name in indexes if name and name.endswith("_id_validator_type")}


def test_the_revision_follows_the_previous_head() -> None:
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    assert len(scripts.get_heads()) == 1
    assert any(script.revision == REVISION for script in scripts.walk_revisions())
    assert _migration().down_revision == "202611070001"


def test_round_trip_on_sqlite(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}", poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _foreign_keys(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        _owner_tables(connection, strategy_type="VARCHAR(11)")
        _exercise(connection, connection.begin_nested)
    engine.dispose()


async def test_round_trip_on_postgresql() -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from arena.config import settings

    engine = create_async_engine(settings.db_url, poolclass=NullPool)
    try:
        connection = await engine.connect()
    except Exception as exc:  # noqa: BLE001 -- drivers raise unwrapped errors here
        await engine.dispose()
        pytest.skip(f"PostgreSQL is unavailable for tests: {exc}")
    schema = f"checker_migration_{uuid.uuid4().hex[:8]}"

    def run(sync_connection: Connection) -> None:
        sync_connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
        # The strategy enum the migration references lives in public.
        sync_connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        _owner_tables(sync_connection, strategy_type="problemvalidatortype")
        _exercise(sync_connection, sync_connection.begin_nested, schema)

    try:
        # Everything, schema included, is rolled back: nothing outlives the test.
        transaction = await connection.begin()
        try:
            await connection.run_sync(run)
        finally:
            await transaction.rollback()
    finally:
        await connection.close()
        await engine.dispose()
