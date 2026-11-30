#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run the real contest-event migration and downgrade with SQLite foreign keys."""

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from shared.contest_events import ContestEventKind

MIGRATION = "migrations.versions.202611280002_contest_events"
_REFERENCED = ("contests", "users", "uber_admins", "problems", "submissions", "tasks", "clarifications")


def _engine() -> Engine:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        for table in _REFERENCED:
            conn.exec_driver_sql(f"CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY)")
            conn.exec_driver_sql(f"INSERT INTO {table} VALUES ('ref')")
        conn.exec_driver_sql("CREATE TABLE submission_judgment_audit (id VARCHAR(36) PRIMARY KEY, message TEXT)")
        conn.exec_driver_sql("CREATE TABLE verdict_overrides (id VARCHAR(36) PRIMARY KEY, reason TEXT)")
        conn.exec_driver_sql("INSERT INTO submission_judgment_audit VALUES ('legacy', 'kept')")
        conn.exec_driver_sql("INSERT INTO verdict_overrides VALUES ('legacy', 'kept')")
    return engine


def _run(engine: Engine, step: str) -> None:
    module = import_module(MIGRATION)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        getattr(module, step)()


def _insert_event(conn: Connection, event_id: str, **overrides: object) -> None:
    values: dict[str, object] = {
        "id": event_id,
        "contest_id": "ref",
        "kind": "REJUDGE",
        "timestamp_seconds": 60,
        "actor_label": "System",
        "visibility": "public",
        "payload": "{}",
    }
    values.update(overrides)
    columns = ", ".join(values)
    placeholders = ", ".join(f":{key}" for key in values)

    conn.execute(text(f"INSERT INTO contest_events ({columns}) VALUES ({placeholders})"), values)


def test_migration_revision_chain() -> None:
    """The migration follows the head it was written against."""
    module = import_module(MIGRATION)
    assert module.revision == "202611280002"
    assert module.down_revision == "202611280001"


def test_frozen_kinds_match_the_enum() -> None:
    """The original migration retains the kinds known at its own revision."""
    assert set(import_module(MIGRATION)._KINDS) == {
        kind.value
        for kind in ContestEventKind
        if kind not in (ContestEventKind.REJUDGE_COMPLETED, ContestEventKind.BALLOON_TASK_ADJUSTED)
    }


def test_upgrade_creates_table_links_and_keeps_legacy_rows() -> None:
    """Legacy audit/override rows survive with a NULL link; a valid event links."""
    engine = _engine()
    _run(engine, "upgrade")
    inspector = inspect(engine)
    assert "contest_events" in inspector.get_table_names()
    indexes = {index["name"] for index in inspector.get_indexes("contest_events")}
    assert {"ix_contest_events_contest_time", "ix_contest_events_contest_kind"} <= indexes
    for table in ("submission_judgment_audit", "verdict_overrides"):
        assert "contest_event_id" in {column["name"] for column in inspector.get_columns(table)}
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        assert conn.exec_driver_sql(
            "SELECT contest_event_id, message FROM submission_judgment_audit WHERE id='legacy'"
        ).one() == (None, "kept")
        _insert_event(conn, "event")
        conn.exec_driver_sql("UPDATE verdict_overrides SET contest_event_id='event' WHERE id='legacy'")
        conn.exec_driver_sql("DELETE FROM contest_events WHERE id='event'")
        assert conn.exec_driver_sql("SELECT contest_event_id FROM verdict_overrides").scalar() is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "UNKNOWN"},
        {"visibility": "teams"},
        {"reason_category": "luck"},
        {"timestamp_seconds": -1},
        {"actor_user_id": "ref", "actor_uberadmin_id": "ref"},
    ],
)
def test_constraints_refuse_invalid_rows(overrides: dict[str, object]) -> None:
    """Kind, visibility, category, time and actor exclusivity are enforced by the database."""
    engine = _engine()
    _run(engine, "upgrade")
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _insert_event(conn, "bad", **overrides)


def test_downgrade_removes_everything_and_keeps_legacy_rows() -> None:
    """Downgrade drops the links and the table without touching existing rows."""
    engine = _engine()
    _run(engine, "upgrade")
    _run(engine, "downgrade")
    inspector = inspect(engine)
    assert "contest_events" not in inspector.get_table_names()
    for table in ("submission_judgment_audit", "verdict_overrides"):
        assert "contest_event_id" not in {column["name"] for column in inspector.get_columns(table)}
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT reason FROM verdict_overrides").scalar() == "kept"
