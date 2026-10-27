#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round trip of the badge pass progress migration (#323).

Runs the real ``upgrade()`` and ``downgrade()`` bodies on the cycle-state table as
it was before: the existing row gains every ``pass_*`` column as ``NULL``, so no
pass is pending, and a downgrade removes them again without touching the row's
watermark or schedule.
"""

from __future__ import annotations

from importlib import import_module

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect

from shared.db_schema.arena.arena_badge_cycle_state import BADGE_PASS_COLUMNS

_MIGRATION = "migrations.versions.202610230001_add_badge_pass_progress"
_BEFORE = ("id", "last_processed_at", "last_reconciled_at", "updated_at")


def _run(engine: Engine, direction: str) -> None:
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(import_module(_MIGRATION), direction)()


def _engine() -> Engine:
    """Return a database holding the cycle-state table and its row as they were before."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE arena_badge_cycle_state (id VARCHAR(16) PRIMARY KEY, last_processed_at DATETIME,"
            " last_reconciled_at DATETIME, updated_at DATETIME NOT NULL, CONSTRAINT"
            " ck_arena_badge_cycle_state_singleton CHECK (id = 'singleton'))"
        )
        connection.exec_driver_sql(
            "INSERT INTO arena_badge_cycle_state VALUES ('singleton', '2026-10-01 00:00:00',"
            " '2026-10-02 00:00:00', '2026-10-02 00:00:00')"
        )
    return engine


def _columns(engine: Engine) -> list[str]:
    return [column["name"] for column in inspect(engine).get_columns("arena_badge_cycle_state")]


def test_revision_chain() -> None:
    module = import_module(_MIGRATION)
    assert (module.revision, module.down_revision) == ("202610230001", "202610150001")


def test_upgrade_adds_every_pass_column_as_null_so_no_pass_is_pending() -> None:
    engine = _engine()
    _run(engine, "upgrade")
    assert _columns(engine) == [*_BEFORE, *BADGE_PASS_COLUMNS]
    with engine.begin() as connection:
        row = connection.exec_driver_sql("SELECT * FROM arena_badge_cycle_state").mappings().one()
    assert all(row[name] is None for name in BADGE_PASS_COLUMNS)
    assert row["last_processed_at"] == "2026-10-01 00:00:00"


def test_downgrade_removes_the_pass_columns_and_keeps_the_row() -> None:
    engine = _engine()
    _run(engine, "upgrade")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE arena_badge_cycle_state SET pass_id = 'p', pass_cursor = 'u', pass_batches = 3"
        )
    _run(engine, "downgrade")
    assert _columns(engine) == list(_BEFORE)
    with engine.begin() as connection:
        row = connection.exec_driver_sql("SELECT * FROM arena_badge_cycle_state").mappings().one()
    assert (row["id"], row["last_reconciled_at"]) == ("singleton", "2026-10-02 00:00:00")
