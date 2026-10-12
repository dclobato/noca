#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run the real migration and prove count snapshots' deletion behavior."""

from __future__ import annotations

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from shared.db_schema.arena import arena_problem_set_verdict_count_snapshots
from shared.enumerations import Verdict

_COUNTS_MIGRATION = "migrations.versions.202610110001_add_arena_problem_set_verdict_counts"
_CHECKS_MIGRATION = "migrations.versions.202610110002_constrain_arena_problem_set_verdict_counts"


def _create_parents(connection: Connection) -> None:
    """Create minimal parent records for count snapshot migration checks."""
    connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    connection.exec_driver_sql("CREATE TABLE arena_problem_sets (id VARCHAR(36) PRIMARY KEY)")
    connection.exec_driver_sql("CREATE TABLE arena_users (id VARCHAR(36) PRIMARY KEY)")
    connection.exec_driver_sql(
        "CREATE TABLE arena_problem_set_membership_snapshots ("
        "problem_set_id VARCHAR(36), snapshot_problem_key VARCHAR(36), problem_id VARCHAR(36), "
        "PRIMARY KEY (problem_set_id, snapshot_problem_key))"
    )
    connection.exec_driver_sql("INSERT INTO arena_problem_sets VALUES ('s')")
    connection.exec_driver_sql("INSERT INTO arena_users VALUES ('u'), ('other')")
    connection.exec_driver_sql("INSERT INTO arena_problem_set_membership_snapshots VALUES ('s', 'p', 'p')")


def test_verdict_count_migration_preserves_purged_history_and_cascades_deletion() -> None:
    """Purge retains counts; user or membership deletion removes them; downgrade preserves parents."""
    migration = import_module(_COUNTS_MIGRATION)
    checks_migration = import_module(_CHECKS_MIGRATION)
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            _create_parents(connection)
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
            assert (
                connection.exec_driver_sql("SELECT verdict_counts_frozen_at FROM arena_problem_sets").scalar() is None
            )
            connection.exec_driver_sql(
                "INSERT INTO arena_problem_set_verdict_count_snapshots VALUES "
                "('s', 'u', 'p', 'WA', 3), ('s', 'other', 'p', 'AC', 1)"
            )
            with Operations.context(MigrationContext.configure(connection)):
                checks_migration.upgrade()
            connection.exec_driver_sql("UPDATE arena_problem_set_membership_snapshots SET problem_id=NULL")
            assert (
                connection.exec_driver_sql(
                    "SELECT sum(submission_count) FROM arena_problem_set_verdict_count_snapshots"
                ).scalar()
                == 4
            )
            connection.exec_driver_sql("DELETE FROM arena_users WHERE id='u'")
            assert (
                connection.exec_driver_sql(
                    "SELECT sum(submission_count) FROM arena_problem_set_verdict_count_snapshots"
                ).scalar()
                == 1
            )
            connection.exec_driver_sql("DELETE FROM arena_problem_set_membership_snapshots")
            assert (
                connection.exec_driver_sql("SELECT count(*) FROM arena_problem_set_verdict_count_snapshots").scalar()
                == 0
            )
            with Operations.context(MigrationContext.configure(connection)):
                checks_migration.downgrade()
                migration.downgrade()
            inspector = inspect(connection)
            assert "arena_problem_set_verdict_count_snapshots" not in inspector.get_table_names()
            assert {column["name"] for column in inspector.get_columns("arena_problem_sets")} == {"id"}
            assert connection.exec_driver_sql("SELECT count(*) FROM arena_problem_sets").scalar() == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("schema_source", ["metadata", "migration"])
@pytest.mark.parametrize("count, verdict", [(0, "WA"), (-1, "AC"), (1, "UNKNOWN"), (1, "")])
def test_count_snapshots_reject_invalid_values(schema_source: str, count: int, verdict: str) -> None:
    """Both fresh schema creation and upgrades enforce the same count/verdict domain."""
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            _create_parents(connection)
            if schema_source == "metadata":
                arena_problem_set_verdict_count_snapshots.create(connection)
            else:
                with Operations.context(MigrationContext.configure(connection)):
                    import_module(_COUNTS_MIGRATION).upgrade()
                    import_module(_CHECKS_MIGRATION).upgrade()
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql(
                    "INSERT INTO arena_problem_set_verdict_count_snapshots VALUES ('s', 'u', 'p', ?, ?)",
                    (verdict, count),
                )
            for known_verdict in Verdict:
                connection.exec_driver_sql(
                    "INSERT INTO arena_problem_set_verdict_count_snapshots VALUES ('s', 'u', 'p', ?, 1)",
                    (known_verdict.value,),
                )
            assert connection.exec_driver_sql(
                "SELECT count(*) FROM arena_problem_set_verdict_count_snapshots"
            ).scalar() == len(Verdict)
    finally:
        engine.dispose()
