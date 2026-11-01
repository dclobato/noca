#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Round-trip the judge diagnostics migration on PostgreSQL and SQLite (#347).

Both tests run the real ``upgrade()``/``downgrade()`` bodies. They build their
own minimal owner tables, in a scratch schema on PostgreSQL and in a fresh file
on SQLite, so the shared test database is never locked or altered.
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

REVISION = "202610260001"
REPLACED = "202610250002"
ROOT = Path(__file__).resolve().parents[1]

_OWNERS = ("submission_judgments", "arena_submission_judgments", "solution_test_runs")


def _migration() -> Any:
    return import_module(f"migrations.versions.{REVISION}_add_judge_diagnostics")


def _owner_tables(connection: Connection) -> None:
    for table in _OWNERS:
        connection.exec_driver_sql(f"CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY)")
    connection.exec_driver_sql("INSERT INTO submission_judgments VALUES ('j1')")


def _exercise(connection: Connection, savepoint: Callable[[], Any], schema: str | None = None) -> None:
    """Upgrade, check the schema and constraints, then downgrade."""
    migration = _migration()
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        inspector = inspect(connection)
        tables = set(inspector.get_table_names(schema=schema))
        assert {"judge_dispatches", "judge_case_attempts"} <= tables
        dispatch_columns = {
            column["name"]: column for column in inspector.get_columns("judge_dispatches", schema=schema)
        }
        assert not dispatch_columns["judge_mode"]["nullable"]
        assert dispatch_columns["cases_started_at"]["nullable"]
        case_columns = {
            column["name"]: column for column in inspector.get_columns("judge_case_attempts", schema=schema)
        }
        for name in ("user_lines", "validator_lines", "user_bytes", "validator_bytes", "repetitions_run"):
            assert case_columns[name]["nullable"]
        assert "uq_judge_case_attempts_case" in {
            constraint["name"] for constraint in inspector.get_unique_constraints("judge_case_attempts", schema=schema)
        }

        connection.exec_driver_sql(
            "INSERT INTO judge_dispatches (id, submission_judgment_id, judge_mode, attempt_token, queued_at,"
            " queued_at_source, dispatched_at, state, end_reason) VALUES ('d1', 'j1', 'standard', 't1',"
            " CURRENT_TIMESTAMP, 'created', CURRENT_TIMESTAMP, 'interrupted', 'judge_failed')"
        )
        connection.exec_driver_sql(
            "INSERT INTO judge_case_attempts (id, dispatch_id, test_case_ordinal, attempt_number, started_at,"
            " finished_at, duration_ms, repetitions_run, failure_reason) VALUES ('c1', 'd1', 1, 1,"
            " CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 5, 3, 'internal_error')"
        )
        for statement in (
            # Unknown judge mode.
            "INSERT INTO judge_dispatches (id, submission_judgment_id, judge_mode, attempt_token, queued_at,"
            " queued_at_source, dispatched_at, state) VALUES ('d2', 'j1', 'other', 't2', CURRENT_TIMESTAMP,"
            " 'created', CURRENT_TIMESTAMP, 'active')",
            # Unknown failure reason.
            "INSERT INTO judge_case_attempts (id, dispatch_id, test_case_ordinal, attempt_number, started_at,"
            " finished_at, duration_ms, failure_reason) VALUES ('c2', 'd1', 2, 1, CURRENT_TIMESTAMP,"
            " CURRENT_TIMESTAMP, 5, 'unknown')",
            # Orphan case row.
            "INSERT INTO judge_case_attempts (id, dispatch_id, test_case_ordinal, attempt_number, started_at,"
            " finished_at, duration_ms) VALUES ('c3', 'missing', 1, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 5)",
        ):
            with pytest.raises(IntegrityError), savepoint():
                connection.exec_driver_sql(statement)

        # Deleting the owner cascades to the dispatch and its case rows.
        connection.exec_driver_sql("DELETE FROM submission_judgments WHERE id = 'j1'")
        assert connection.exec_driver_sql("SELECT count(*) FROM judge_dispatches").scalar() == 0
        assert connection.exec_driver_sql("SELECT count(*) FROM judge_case_attempts").scalar() == 0

        migration.downgrade()
        remaining = set(inspect(connection).get_table_names(schema=schema))
        assert not {"judge_dispatches", "judge_case_attempts"} & remaining


def test_the_revision_replaces_the_unreleased_interactive_one() -> None:
    """A single head, parented on the revision before ``202610250002``, which is gone."""
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    # One head, with this revision in its history; later revisions may follow it.
    assert len(scripts.get_heads()) == 1
    assert any(script.revision == REVISION for script in scripts.walk_revisions())
    assert _migration().down_revision == "202610250001"
    assert all(script.revision != REPLACED for script in scripts.walk_revisions())
    assert all(REPLACED not in (script.down_revision or ()) for script in scripts.walk_revisions())


def test_round_trip_on_sqlite(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}", poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _foreign_keys(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        _owner_tables(connection)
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
    schema = f"judge_migration_{uuid.uuid4().hex[:8]}"

    def run(sync_connection: Connection) -> None:
        sync_connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
        # The enum types the migration references live in public.
        sync_connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        _owner_tables(sync_connection)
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
