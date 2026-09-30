#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round-trip coverage for durable Arena judgment recovery metadata."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect

_MIGRATION = Path(__file__).resolve().parents[2] / "migrations/versions/202609180001_add_arena_judgment_recovery.py"
_NEW_COLUMNS = {
    "operational_attempt_count",
    "last_operational_reason",
    "retry_not_before",
    "held_at",
    "hold_reason",
}


def _load() -> ModuleType:
    """Load the numeric migration module by path."""
    spec = importlib.util.spec_from_file_location("arena_judgment_recovery_migration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine: Engine, direction: str) -> None:
    """Execute the real migration body through Alembic operations."""
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), direction)()


def test_upgrade_and_downgrade_preserve_existing_rows(tmp_path: Path) -> None:
    """Batch mode adds safe defaults and removes all recovery columns on SQLite."""
    engine = create_engine(f"sqlite:///{tmp_path / 'recovery.sqlite3'}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE arena_submission_judgments (id VARCHAR(36) PRIMARY KEY, status VARCHAR(20) NOT NULL)"
        )
        connection.exec_driver_sql("INSERT INTO arena_submission_judgments (id, status) VALUES ('j1', 'QUEUED')")

    _run(engine, "upgrade")
    columns = {item["name"] for item in inspect(engine).get_columns("arena_submission_judgments")}
    assert columns >= _NEW_COLUMNS
    with engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT status, operational_attempt_count FROM arena_submission_judgments WHERE id = 'j1'"
        ).one()
    assert row == ("QUEUED", 0)

    _run(engine, "downgrade")
    columns = {item["name"] for item in inspect(engine).get_columns("arena_submission_judgments")}
    assert not (_NEW_COLUMNS & columns)
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT status FROM arena_submission_judgments WHERE id = 'j1'").scalar()
            == "QUEUED"
        )
