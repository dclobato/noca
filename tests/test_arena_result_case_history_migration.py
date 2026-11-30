#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Round-trip the Arena result-history migration on PostgreSQL and SQLite (#14).

Both tests run the real ``upgrade()``/``downgrade()`` bodies against minimal tables
shaped like the pre-migration schema, with rows already in them -- in a scratch
schema on PostgreSQL (where the case foreign key carries its generated name) and a
fresh file on SQLite (where it is unnamed, and foreign keys are enforced) -- so the
shared test database is never altered.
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

REVISION = "202611250001"
ROOT = Path(__file__).resolve().parents[1]
_INTERNAL_FAILURE_CHECK = "(internal_failure AND verdict IS NULL) OR (NOT internal_failure AND verdict IS NOT NULL)"


def _migration() -> Any:
    return import_module(f"migrations.versions.{REVISION}_arena_result_case_history")


def _predecessor(connection: Connection, *, bigint: str, boolean_false: str) -> None:
    """Create the pre-migration shape with rows; case ``t2`` currently sits at ordinal 2."""
    connection.exec_driver_sql(
        f"CREATE TABLE arena_problems (id VARCHAR(36) PRIMARY KEY, artifact_generation {bigint} NOT NULL DEFAULT 0)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE arena_submissions (id VARCHAR(36) PRIMARY KEY,"
        " problem_id VARCHAR(36) NOT NULL REFERENCES arena_problems(id) ON DELETE CASCADE)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE arena_submission_judgments (id VARCHAR(36) PRIMARY KEY,"
        " submission_id VARCHAR(36) NOT NULL REFERENCES arena_submissions(id) ON DELETE CASCADE,"
        " status VARCHAR(20) NOT NULL)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE arena_test_cases (id VARCHAR(36) PRIMARY KEY,"
        " problem_id VARCHAR(36) NOT NULL REFERENCES arena_problems(id) ON DELETE CASCADE, ordinal INTEGER NOT NULL)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE arena_submission_test_results (id VARCHAR(36) PRIMARY KEY,"
        " judgment_id VARCHAR(36) NOT NULL REFERENCES arena_submission_judgments(id) ON DELETE CASCADE,"
        " test_case_id VARCHAR(36) NOT NULL REFERENCES arena_test_cases(id) ON DELETE CASCADE,"
        f" verdict VARCHAR(10), internal_failure BOOLEAN NOT NULL DEFAULT {boolean_false},"
        " CONSTRAINT uq_arena_submission_test_results_case UNIQUE (judgment_id, test_case_id),"
        f" CONSTRAINT ck_arena_submission_test_results_internal_failure CHECK ({_INTERNAL_FAILURE_CHECK}))"
    )
    connection.exec_driver_sql(
        "CREATE TABLE arena_submission_output_checker_attempts (id VARCHAR(36) PRIMARY KEY,"
        " judgment_id VARCHAR(36) NOT NULL REFERENCES arena_submission_judgments(id) ON DELETE CASCADE,"
        " test_case_ordinal INTEGER NOT NULL)"
    )
    connection.exec_driver_sql("INSERT INTO arena_problems VALUES ('p1', 7)")
    connection.exec_driver_sql("INSERT INTO arena_submissions VALUES ('s1', 'p1')")
    connection.exec_driver_sql("INSERT INTO arena_submission_judgments VALUES ('a1', 's1', 'DONE')")
    connection.exec_driver_sql("INSERT INTO arena_test_cases VALUES ('t1', 'p1', 1)")
    connection.exec_driver_sql("INSERT INTO arena_test_cases VALUES ('t2', 'p1', 2)")
    # A checker judgment: case 1 accepted, case 2 its stopping case.
    connection.exec_driver_sql(
        f"INSERT INTO arena_submission_test_results VALUES ('r1', 'a1', 't1', 'AC', {boolean_false})"
    )
    connection.exec_driver_sql(
        f"INSERT INTO arena_submission_test_results VALUES ('r2', 'a1', 't2', 'WA', {boolean_false})"
    )
    connection.exec_driver_sql("INSERT INTO arena_submission_output_checker_attempts VALUES ('k1', 'a1', 2)")


def _case_fk(connection: Connection, schema: str | None) -> dict[str, Any]:
    keys = inspect(connection).get_foreign_keys("arena_submission_test_results", schema=schema)
    return next(key for key in keys if key["constrained_columns"] == ["test_case_id"])


def _insert_result(connection: Connection, row_id: str, case_id: str | None, ordinal: int, verdict: str) -> None:
    case = "NULL" if case_id is None else f"'{case_id}'"
    connection.exec_driver_sql(
        "INSERT INTO arena_submission_test_results (id, judgment_id, test_case_id, test_case_ordinal, verdict)"
        f" VALUES ('{row_id}', 'a1', {case}, {ordinal}, '{verdict}')"
    )


def _exercise(connection: Connection, savepoint: Callable[[], Any], schema: str | None = None) -> None:
    """Upgrade, prove history survives a case deletion, then downgrade."""
    migration = _migration()
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()

        # Pre-upgrade rows are backfilled from the data current at the upgrade.
        assert connection.exec_driver_sql("SELECT test_data_generation FROM arena_submission_judgments").scalar() == 7
        ordinals = {
            row[0]: row[1]
            for row in connection.exec_driver_sql("SELECT id, test_case_ordinal FROM arena_submission_test_results")
        }
        assert ordinals == {"r1": 1, "r2": 2}

        columns = {
            c["name"]: c for c in inspect(connection).get_columns("arena_submission_test_results", schema=schema)
        }
        assert columns["test_case_id"]["nullable"]
        assert not columns["test_case_ordinal"]["nullable"]
        foreign_key = _case_fk(connection, schema)
        assert foreign_key["name"] == "arena_submission_test_results_test_case_id_fkey"
        assert (foreign_key.get("options") or {}).get("ondelete") == "SET NULL"

        # Deleting a case keeps its result, with the judgment-time ordinal.
        connection.exec_driver_sql("DELETE FROM arena_test_cases WHERE id = 't2'")
        rows = connection.exec_driver_sql(
            "SELECT id, test_case_id, test_case_ordinal, verdict FROM arena_submission_test_results ORDER BY id"
        ).all()
        assert [tuple(row) for row in rows] == [("r1", "t1", 1, "AC"), ("r2", None, 2, "WA")]

        # One row per (judgment, ordinal); ordinals start at 1; the old CHECK survived.
        with pytest.raises(IntegrityError), savepoint():
            _insert_result(connection, "r3", None, 2, "WA")
        with pytest.raises(IntegrityError), savepoint():
            _insert_result(connection, "r3", None, 0, "WA")
        with pytest.raises(IntegrityError), savepoint():
            connection.exec_driver_sql("UPDATE arena_submission_test_results SET verdict = NULL WHERE id = 'r1'")
        with pytest.raises(IntegrityError), savepoint():
            connection.exec_driver_sql("UPDATE arena_submission_test_results SET test_case_ordinal = NULL")
        _insert_result(connection, "r3", None, 3, "AC")

        migration.downgrade()

        # Rows whose case is gone are what the old cascade would have removed.
        assert connection.exec_driver_sql("SELECT id FROM arena_submission_test_results").scalars().all() == ["r1"]
        judgment_columns = {
            c["name"] for c in inspect(connection).get_columns("arena_submission_judgments", schema=schema)
        }
        assert "test_data_generation" not in judgment_columns
        result_columns = {
            c["name"]: c for c in inspect(connection).get_columns("arena_submission_test_results", schema=schema)
        }
        assert "test_case_ordinal" not in result_columns
        assert not result_columns["test_case_id"]["nullable"]
        # Dropping the judgment column never cascaded into the judgment's children.
        assert connection.exec_driver_sql("SELECT id FROM arena_submission_judgments").scalars().all() == ["a1"]
        assert connection.exec_driver_sql(
            "SELECT id FROM arena_submission_output_checker_attempts"
        ).scalars().all() == ["k1"]
        # The per-case key and the cascade are back.
        with pytest.raises(IntegrityError), savepoint():
            connection.exec_driver_sql(
                "INSERT INTO arena_submission_test_results (id, judgment_id, test_case_id, verdict)"
                " VALUES ('r4', 'a1', 't1', 'WA')"
            )
        assert (_case_fk(connection, schema).get("options") or {}).get("ondelete") == "CASCADE"
        connection.exec_driver_sql("DELETE FROM arena_test_cases WHERE id = 't1'")
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM arena_submission_test_results").scalar() == 0


def test_the_revision_follows_the_previous_head() -> None:
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    # One head, with this revision in its history; later revisions may follow it.
    assert len(scripts.get_heads()) == 1
    assert any(script.revision == REVISION for script in scripts.walk_revisions())
    assert _migration().down_revision == "202611210001"


def test_round_trip_on_sqlite(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}", poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _foreign_keys(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        _predecessor(connection, bigint="INTEGER", boolean_false="0")
        assert _case_fk(connection, None)["name"] is None, "the SQLite predecessor's case FK is unnamed"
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
    schema = f"arena_result_history_{uuid.uuid4().hex[:8]}"

    def run(sync_connection: Connection) -> None:
        sync_connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
        sync_connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        _predecessor(sync_connection, bigint="BIGINT", boolean_false="FALSE")
        assert _case_fk(sync_connection, schema)["name"] == "arena_submission_test_results_test_case_id_fkey"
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


def test_legacy_rows_keep_what_readers_showed_before_the_upgrade(tmp_path: Path) -> None:
    """Scope change 4: the backfill reproduces the pre-upgrade view; only later edits are tracked."""
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}", poolclass=NullPool)
    with engine.begin() as connection:
        _predecessor(connection, bigint="INTEGER", boolean_false="0")
        # A standard WA judged when its case sat elsewhere; the case now sits at ordinal 3.
        connection.exec_driver_sql("INSERT INTO arena_test_cases VALUES ('t3', 'p1', 3)")
        connection.exec_driver_sql("INSERT INTO arena_submission_judgments VALUES ('a2', 's1', 'DONE')")
        connection.exec_driver_sql("INSERT INTO arena_submission_test_results VALUES ('r5', 'a2', 't3', 'WA', 0)")
        # A checker judgment reordered before the upgrade: its attempt says case 1, its case is now 2.
        connection.exec_driver_sql("INSERT INTO arena_submission_judgments VALUES ('a3', 's1', 'DONE')")
        connection.exec_driver_sql("INSERT INTO arena_submission_test_results VALUES ('r6', 'a3', 't2', 'WA', 0)")
        connection.exec_driver_sql("INSERT INTO arena_submission_output_checker_attempts VALUES ('k3', 'a3', 1)")
        # What the readers showed before the upgrade: the case's current ordinal.
        before = dict(
            connection.exec_driver_sql(
                "SELECT r.id, c.ordinal FROM arena_submission_test_results r"
                " JOIN arena_test_cases c ON c.id = r.test_case_id"
            ).all()
        )

        with Operations.context(MigrationContext.configure(connection)):
            _migration().upgrade()

        after = dict(
            connection.exec_driver_sql("SELECT id, test_case_ordinal FROM arena_submission_test_results").all()
        )
        assert after == before == {"r1": 1, "r2": 2, "r5": 3, "r6": 2}
        # The checker's attempt and result still disagree, so its feedback stays hidden as before.
        assert (
            connection.exec_driver_sql(
                "SELECT test_case_ordinal FROM arena_submission_output_checker_attempts WHERE id = 'k3'"
            ).scalar()
            != after["r6"]
        )
        # Every legacy judgment matches the current publication, so its diff still shows ...
        generations = set(
            connection.exec_driver_sql("SELECT test_data_generation FROM arena_submission_judgments").scalars()
        )
        assert generations == {7}
        # ... until the next edit moves the problem past it.
        connection.exec_driver_sql("UPDATE arena_problems SET artifact_generation = artifact_generation + 1")
        current = connection.exec_driver_sql("SELECT artifact_generation FROM arena_problems").scalar()
        assert all(generation != current for generation in generations)
    engine.dispose()
