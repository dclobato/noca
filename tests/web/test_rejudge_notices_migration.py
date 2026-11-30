#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run the real rejudge notice migration with enforcing SQLite foreign keys."""

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from shared.contest_events import ContestEventKind
from tests.web.test_contest_events_migration import _engine, _insert_event, _run

MIGRATION = import_module("migrations.versions.202611280007_rejudge_notices")


def test_schema_upgrade_and_downgrade_keep_existing_references() -> None:
    """SQLite table swaps preserve inbound links and refuse incompatible rows."""
    engine = _engine()
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE clarifications ADD COLUMN team_id VARCHAR(36) NOT NULL DEFAULT 'ref'")
        conn.exec_driver_sql("ALTER TABLE clarifications ADD COLUMN judge_id VARCHAR(36)")
        conn.exec_driver_sql("ALTER TABLE clarifications ADD COLUMN problem_id VARCHAR(36)")
        conn.exec_driver_sql("ALTER TABLE clarifications ADD COLUMN is_announcement BOOLEAN NOT NULL DEFAULT FALSE")
        conn.exec_driver_sql("ALTER TABLE clarifications ADD COLUMN is_contest_public BOOLEAN NOT NULL DEFAULT FALSE")
        conn.exec_driver_sql("ALTER TABLE clarifications ADD COLUMN answer VARCHAR(1024)")
        conn.exec_driver_sql("ALTER TABLE clarifications ADD COLUMN answered_at DATETIME")
    _run(engine, "upgrade")
    with engine.begin() as conn:
        _insert_event(conn, "start", clarification_id="ref")
        conn.exec_driver_sql("UPDATE submission_judgment_audit SET contest_event_id = 'start' WHERE id = 'legacy'")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        MIGRATION.upgrade()
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("SELECT clarification_id FROM contest_events").scalar() == "ref"
        assert conn.exec_driver_sql("SELECT contest_event_id FROM submission_judgment_audit").scalar() == "start"
        assert {*MIGRATION._PREVIOUS_KINDS, MIGRATION._COMPLETED} == {
            kind.value for kind in ContestEventKind if kind is not ContestEventKind.BALLOON_TASK_ADJUSTED
        }

    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO clarifications (id, team_id) VALUES ('bad', NULL)")
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO pending_rejudges VALUES ('start', 'ref')")
    with (
        pytest.raises(RuntimeError, match="discard"),
        engine.begin() as conn,
        Operations.context(MigrationContext.configure(conn)),
    ):
        MIGRATION.downgrade()
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM pending_rejudges")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        MIGRATION.downgrade()
        assert conn.exec_driver_sql("SELECT clarification_id FROM contest_events").scalar() == "ref"
        assert conn.exec_driver_sql("SELECT contest_event_id FROM submission_judgment_audit").scalar() == "start"


@pytest.mark.asyncio
async def test_postgresql_round_trip_uses_an_isolated_schema() -> None:
    """Exercise the production dialect without modifying the resident test schema."""
    from uuid import uuid4

    from sqlalchemy.pool import NullPool

    from web.database import create_engine

    engine = create_engine(poolclass=NullPool)
    try:
        try:
            conn = await engine.connect()
        except Exception as exc:
            pytest.skip(f"PostgreSQL unavailable for migration test: {type(exc).__name__}")
        try:
            tx = await conn.begin()
            try:
                schema = "noca_rejudge_test_" + uuid4().hex
                await conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
                await conn.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
                await conn.run_sync(_postgresql_round_trip)
            finally:
                await tx.rollback()
        finally:
            await conn.close()
    finally:
        await engine.dispose()


def _postgresql_round_trip(conn: Connection) -> None:
    """Create the referenced rows and run the real migration in both directions."""
    for table in ("contests", "users", "uber_admins", "problems", "submissions", "tasks"):
        conn.exec_driver_sql(f"CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO {table} VALUES ('ref')")
    conn.exec_driver_sql(
        "CREATE TABLE clarifications (id VARCHAR(36) PRIMARY KEY, team_id VARCHAR(36) NOT NULL, "
        "judge_id VARCHAR(36), problem_id VARCHAR(36), is_announcement BOOLEAN NOT NULL DEFAULT FALSE, "
        "is_contest_public BOOLEAN NOT NULL DEFAULT FALSE, answer VARCHAR(1024), answered_at TIMESTAMPTZ)"
    )
    conn.exec_driver_sql("CREATE TABLE submission_judgment_audit (id VARCHAR(36) PRIMARY KEY)")
    conn.exec_driver_sql("CREATE TABLE verdict_overrides (id VARCHAR(36) PRIMARY KEY)")
    conn.exec_driver_sql("INSERT INTO clarifications (id, team_id) VALUES ('ref', 'ref')")
    with Operations.context(MigrationContext.configure(conn)):
        import_module("migrations.versions.202611280002_contest_events").upgrade()
        _insert_event(conn, "existing", clarification_id="ref")
        MIGRATION.upgrade()
        assert conn.exec_driver_sql("SELECT clarification_id FROM contest_events").scalar() == "ref"
        assert conn.exec_driver_sql(
            "SELECT reloptions FROM pg_class WHERE oid = 'pending_rejudges'::regclass"
        ).scalar() == ["autovacuum_vacuum_scale_factor=0.05"]
        MIGRATION.downgrade()
        assert conn.exec_driver_sql("SELECT clarification_id FROM contest_events").scalar() == "ref"
