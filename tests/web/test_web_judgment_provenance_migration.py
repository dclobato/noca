#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Verify migration of Web judgment provenance with SQLite foreign keys on."""

from importlib import import_module

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect

MIGRATION = "migrations.versions.202611280003_web_judgment_provenance"


def test_provenance_round_trip_keeps_legacy_results() -> None:
    """Backfill completed runs, leave queued runs unstamped, and preserve children on downgrade."""
    migration = import_module(MIGRATION)
    engine = create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.exec_driver_sql("CREATE TABLE problems (id TEXT PRIMARY KEY, artifact_generation INTEGER NOT NULL)")
        conn.exec_driver_sql("CREATE TABLE submissions (id TEXT PRIMARY KEY, problem_id TEXT REFERENCES problems(id))")
        conn.exec_driver_sql(
            "CREATE TABLE submission_judgments (id TEXT PRIMARY KEY, "
            "submission_id TEXT REFERENCES submissions(id), status TEXT NOT NULL)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE submission_test_results (judgment_id TEXT REFERENCES submission_judgments(id) "
            "ON DELETE CASCADE)"
        )
        conn.exec_driver_sql("INSERT INTO problems VALUES ('p1', 37), ('p2', 71)")
        conn.exec_driver_sql("INSERT INTO submissions VALUES ('s1', 'p1'), ('s2', 'p2')")
        conn.exec_driver_sql(
            "INSERT INTO submission_judgments VALUES "
            "('done', 's1', 'DONE'), ('queued', 's1', 'QUEUED'), "
            "('failed', 's2', 'FAILED'), ('superseded', 's2', 'SUPERSEDED')"
        )
        conn.exec_driver_sql("INSERT INTO submission_test_results VALUES ('done')")

        migration.upgrade()
        generations = dict(conn.exec_driver_sql("SELECT id, test_data_generation FROM submission_judgments").all())
        assert generations == {"done": 37, "queued": None, "failed": 71, "superseded": 71}
        migration.downgrade()
        assert "test_data_generation" not in {col["name"] for col in inspect(conn).get_columns("submission_judgments")}
        assert conn.exec_driver_sql("SELECT judgment_id FROM submission_test_results").scalar_one() == "done"
