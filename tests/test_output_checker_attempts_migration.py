#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Round-trip the output-checker attempts migration on PostgreSQL and SQLite (#381, #8).

Both tests run the real ``upgrade()``/``downgrade()`` bodies against minimal owner
and result tables shaped like the pre-migration schema, with rows already in
them -- in a scratch schema on PostgreSQL and a fresh file on SQLite (foreign
keys on) -- so the shared test database is never altered.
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

from shared.db_schema._output_checker_attempt_table import INTERNAL_FAILURE_CHECK, output_checker_attempt_checks

REVISION = "202611210001"
ROOT = Path(__file__).resolve().parents[1]

_ATTEMPTS = (
    ("submission_output_checker_attempts", "judgment_id", "j1", "submission_output_checker"),
    ("arena_submission_output_checker_attempts", "judgment_id", "a1", "arena_submission_output_checker"),
    ("solution_test_output_checker_attempts", "solution_test_run_id", "s1", "solution_test_output_checker"),
    ("profiling_output_checker_attempts", "profiling_run_id", "p1", "profiling_output_checker"),
)
_RESULTS = (
    "submission_test_results",
    "arena_submission_test_results",
    "solution_test_case_results",
    "profiling_case_results",
)


def _migration() -> Any:
    return import_module(f"migrations.versions.{REVISION}_output_checker_attempts")


def _owner_tables(connection: Connection, *, verdict_type: str) -> None:
    """Create the pre-migration shape of the owners and result tables, with rows."""
    for table, row_id in (
        ("submission_judgments", "j1"),
        ("arena_submission_judgments", "a1"),
        ("solution_test_runs", "s1"),
        ("profiling_runs", "p1"),
        ("test_cases", "t1"),
        ("arena_test_cases", "t1"),
    ):
        connection.exec_driver_sql(f"CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql(f"INSERT INTO {table} VALUES ('{row_id}')")
        if table.startswith(("test", "arena_test")):
            connection.exec_driver_sql(f"INSERT INTO {table} VALUES ('t2')")
    connection.exec_driver_sql(
        "CREATE TABLE submission_test_results (id VARCHAR(36) PRIMARY KEY,"
        " judgment_id VARCHAR(36) NOT NULL REFERENCES submission_judgments(id) ON DELETE CASCADE,"
        " test_case_id VARCHAR(36) NOT NULL REFERENCES test_cases(id) ON DELETE CASCADE,"
        f" verdict {verdict_type} NOT NULL, stdout_excerpt TEXT, stderr_excerpt TEXT,"
        " CONSTRAINT uq_submission_test_results_case UNIQUE (judgment_id, test_case_id))"
    )
    connection.exec_driver_sql(
        "CREATE TABLE arena_submission_test_results (id VARCHAR(36) PRIMARY KEY,"
        " judgment_id VARCHAR(36) NOT NULL REFERENCES arena_submission_judgments(id) ON DELETE CASCADE,"
        " test_case_id VARCHAR(36) NOT NULL REFERENCES arena_test_cases(id) ON DELETE CASCADE,"
        " verdict VARCHAR(10) NOT NULL, stdout_excerpt TEXT, stderr_excerpt TEXT,"
        " CONSTRAINT uq_arena_submission_test_results_judgment UNIQUE (judgment_id))"
    )
    connection.exec_driver_sql(
        "CREATE TABLE solution_test_case_results (id VARCHAR(36) PRIMARY KEY,"
        " solution_test_run_id VARCHAR(36) NOT NULL REFERENCES solution_test_runs(id) ON DELETE CASCADE,"
        " test_case_id VARCHAR(36) REFERENCES test_cases(id) ON DELETE SET NULL, ordinal INTEGER NOT NULL,"
        f" verdict {verdict_type} NOT NULL,"
        " CONSTRAINT ck_solution_test_case_results_ordinal_positive CHECK (ordinal >= 1))"
    )
    connection.exec_driver_sql(
        "CREATE TABLE profiling_case_results (id VARCHAR(36) PRIMARY KEY,"
        " profiling_run_id VARCHAR(36) NOT NULL REFERENCES profiling_runs(id) ON DELETE CASCADE,"
        " test_case_id VARCHAR(36) NOT NULL REFERENCES test_cases(id) ON DELETE CASCADE, ordinal INTEGER NOT NULL,"
        f" verdict {verdict_type} NOT NULL,"
        " CONSTRAINT uq_profiling_case_results_case UNIQUE (profiling_run_id, test_case_id))"
    )
    connection.exec_driver_sql("INSERT INTO submission_test_results VALUES ('r1', 'j1', 't1', 'WA', 'out', 'err')")
    connection.exec_driver_sql("INSERT INTO arena_submission_test_results VALUES ('r1', 'a1', 't1', 'WA', NULL, NULL)")
    connection.exec_driver_sql("INSERT INTO solution_test_case_results VALUES ('r1', 's1', 't1', 1, 'AC')")
    connection.exec_driver_sql("INSERT INTO profiling_case_results VALUES ('r1', 'p1', 't1', 1, 'AC')")


def _attempt_insert(table: str, owner: str, owner_id: str, attempt: int, values: str) -> str:
    return (
        f"INSERT INTO {table} (id, {owner}, test_case_ordinal, attempt_number, exit_code, exit_signal,"
        " wall_time_ms, memory_kb, stdout_bytes, checker_verdict, failure_reason, created_at)"
        f" VALUES ('{uuid.uuid4()}', '{owner_id}', 1, {attempt}, {values}, CURRENT_TIMESTAMP)"
    )


def _exercise(connection: Connection, savepoint: Callable[[], Any], schema: str | None = None) -> None:
    """Upgrade, check constraints and existing rows, then downgrade."""
    migration = _migration()
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        inspector = inspect(connection)

        for table, owner, owner_id, prefix in _ATTEMPTS:
            checks = {check["name"] for check in inspector.get_check_constraints(table, schema=schema)}
            assert {name for name, _ in output_checker_attempt_checks(prefix)} <= checks
            connection.exec_driver_sql(_attempt_insert(table, owner, owner_id, 1, "1, NULL, 5, 10, 3, 'WA', NULL"))
            connection.exec_driver_sql(
                _attempt_insert(table, owner, owner_id, 2, "NULL, NULL, NULL, NULL, NULL, NULL, 'staging'")
            )
            # Each invalid row gets a free (owner, attempt) slot, so only the CHECK it
            # targets can reject it; the error must name that constraint.
            connection.exec_driver_sql(f"DELETE FROM {table}")
            for values, check in (
                ("0, NULL, 5, 10, 3, 'AC', 'signal'", "outcome_exclusive"),  # verdict and failure together
                ("NULL, NULL, NULL, NULL, NULL, NULL, NULL", "outcome_exclusive"),  # neither
                ("0, NULL, 5, 10, 3, 'TLE', NULL", "checker_verdict"),  # not a checker verdict
                ("NULL, NULL, NULL, NULL, NULL, NULL, 'bogus'", "failure_reason"),  # unknown reason
                ("3, NULL, 5, 10, 3, NULL, 'staging'", "staging_has_no_process"),  # staging with process fields
                ("0, NULL, -5, 10, 3, 'AC', NULL", "non_negative"),  # negative measurement
            ):
                with pytest.raises(IntegrityError, match=f"ck_{prefix}_{check}"), savepoint():
                    connection.exec_driver_sql(_attempt_insert(table, owner, owner_id, 1, values))
            connection.exec_driver_sql(_attempt_insert(table, owner, owner_id, 1, "1, NULL, 5, 10, 3, 'WA', NULL"))
            connection.exec_driver_sql(
                _attempt_insert(table, owner, owner_id, 2, "NULL, NULL, NULL, NULL, NULL, NULL, 'staging'")
            )
            with pytest.raises(IntegrityError), savepoint():  # attempt 3
                connection.exec_driver_sql(_attempt_insert(table, owner, owner_id, 3, "0, NULL, 5, 10, 3, 'AC', NULL"))
            with pytest.raises(IntegrityError), savepoint():  # duplicate attempt number
                connection.exec_driver_sql(_attempt_insert(table, owner, owner_id, 2, "0, NULL, 5, 10, 3, 'AC', NULL"))

        for table in _RESULTS:
            columns = {column["name"]: column for column in inspector.get_columns(table, schema=schema)}
            assert columns["verdict"]["nullable"]
            assert not columns["internal_failure"]["nullable"]
            # The existing row keeps its verdict and gains a false flag.
            flags = connection.exec_driver_sql(f"SELECT verdict, internal_failure FROM {table}").all()
            assert len(flags) == 1 and flags[0][0] is not None and not flags[0][1]
            with pytest.raises(IntegrityError), savepoint():
                connection.exec_driver_sql(f"UPDATE {table} SET verdict = NULL")
            with pytest.raises(IntegrityError), savepoint():
                connection.exec_driver_sql(f"UPDATE {table} SET internal_failure = TRUE")
        profiling = {column["name"] for column in inspector.get_columns("profiling_case_results", schema=schema)}
        assert {"stdout_excerpt", "stderr_excerpt"} <= profiling

        # An internal-failure row, and Arena rows per case.
        connection.exec_driver_sql(
            "INSERT INTO submission_test_results (id, judgment_id, test_case_id, verdict, internal_failure)"
            " VALUES ('r2', 'j1', 't2', NULL, TRUE)"
        )
        connection.exec_driver_sql(
            "INSERT INTO arena_submission_test_results (id, judgment_id, test_case_id, verdict)"
            " VALUES ('r2', 'a1', 't2', 'AC')"
        )
        with pytest.raises(IntegrityError), savepoint():
            connection.exec_driver_sql(
                "INSERT INTO arena_submission_test_results (id, judgment_id, test_case_id, verdict)"
                " VALUES ('r3', 'a1', 't2', 'AC')"
            )
        # The pre-existing CHECK survives the batch rebuild.
        with pytest.raises(IntegrityError), savepoint():
            connection.exec_driver_sql("UPDATE solution_test_case_results SET ordinal = 0")

        migration.downgrade()
        inspector = inspect(connection)
        tables = set(inspector.get_table_names(schema=schema))
        assert not {table for table, *_ in _ATTEMPTS} & tables
        for table in _RESULTS:
            columns = {column["name"]: column for column in inspector.get_columns(table, schema=schema)}
            assert "internal_failure" not in columns
            assert not columns["verdict"]["nullable"]
        assert connection.exec_driver_sql("SELECT id FROM submission_test_results").scalars().all() == ["r1"]
        # Arena collapses to its stopping row, under the old one-row constraint.
        assert connection.exec_driver_sql("SELECT id FROM arena_submission_test_results").scalars().all() == ["r1"]
        with pytest.raises(IntegrityError), savepoint():
            connection.exec_driver_sql(
                "INSERT INTO arena_submission_test_results (id, judgment_id, test_case_id, verdict)"
                " VALUES ('r4', 'a1', 't2', 'WA')"
            )
        profiling = {column["name"] for column in inspector.get_columns("profiling_case_results", schema=schema)}
        assert not {"stdout_excerpt", "stderr_excerpt"} & profiling


def test_the_revision_follows_the_previous_head() -> None:
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    # One head, with this revision in its history; later revisions may follow it.
    assert len(scripts.get_heads()) == 1
    assert any(script.revision == REVISION for script in scripts.walk_revisions())
    assert _migration().down_revision == "202611070001"


def test_the_frozen_checks_match_the_schema() -> None:
    migration = _migration()
    for _table, _owner, _owner_id, prefix in _ATTEMPTS:
        assert migration._attempt_checks(prefix) == output_checker_attempt_checks(prefix)
    assert migration._INTERNAL_FAILURE_CHECK == INTERNAL_FAILURE_CHECK


def test_round_trip_on_sqlite(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}", poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _foreign_keys(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        _owner_tables(connection, verdict_type="VARCHAR(3)")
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
    schema = f"checker_attempts_{uuid.uuid4().hex[:8]}"

    def run(sync_connection: Connection) -> None:
        from tests.test_output_checker_strategy_migration import _owner_tables as _validator_owner_tables

        sync_connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
        # The verdict enum the migration references lives in public.
        sync_connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        _validator_owner_tables(sync_connection, strategy_type="problemvalidatortype")
        _owner_tables(sync_connection, verdict_type="verdict")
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
