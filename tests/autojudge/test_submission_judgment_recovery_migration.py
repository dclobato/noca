#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round-trip and backfill coverage for Web judgment recovery metadata."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect

_MIGRATION = (
    Path(__file__).resolve().parents[2] / "migrations/versions/202610300001_add_submission_judgment_recovery.py"
)
_NEW_COLUMNS = {
    "operational_attempt_count",
    "last_operational_reason",
    "retry_not_before",
    "held_at",
    "hold_reason",
    "last_progress_at",
}


def _load() -> ModuleType:
    """Load the numeric migration module by path."""
    spec = importlib.util.spec_from_file_location("submission_judgment_recovery_migration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine: Engine, direction: str) -> None:
    """Execute the real migration body through Alembic operations."""
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), direction)()


def _seed(engine: Engine) -> None:
    """Create the pre-migration tables with one row per interesting state."""
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE submission_judgments (id VARCHAR(36) PRIMARY KEY, status VARCHAR(20) NOT NULL, "
            "attempt_token VARCHAR(72))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE submission_judgment_audit (id INTEGER PRIMARY KEY, judgment_id VARCHAR(36), "
            "event_type VARCHAR(40), to_status VARCHAR(20))"
        )
        connection.exec_driver_sql(
            "INSERT INTO submission_judgments (id, status, attempt_token) VALUES "
            "('queued', 'QUEUED', NULL), ('retried', 'JUDGING', 'tok'), ('unknown', 'DISPATCHED', 'tok2'), "
            "('done', 'DONE', NULL)"
        )
        for judgment_id, count in (("queued", 2), ("retried", 2), ("done", 3)):
            for _ in range(count):
                connection.exec_driver_sql(
                    "INSERT INTO submission_judgment_audit (judgment_id, event_type, to_status) "
                    f"VALUES ('{judgment_id}', 'STATUS_CHANGE', 'DISPATCHED')"
                )
        connection.exec_driver_sql(
            "INSERT INTO submission_judgment_audit (judgment_id, event_type, to_status) "
            "VALUES ('retried', 'STATUS_CHANGE', 'JUDGING')"
        )


def test_upgrade_backfills_budget_and_holds_unknown_budget(tmp_path: Path) -> None:
    """Counts come from the audit log; a mid-flight run with no audit is held, never reset."""
    engine = create_engine(f"sqlite:///{tmp_path / 'recovery.sqlite3'}")
    _seed(engine)

    _run(engine, "upgrade")

    assert {item["name"] for item in inspect(engine).get_columns("submission_judgments")} >= _NEW_COLUMNS
    assert "ix_submission_judgments_recoverable" in {
        item["name"] for item in inspect(engine).get_indexes("submission_judgments")
    }
    with engine.connect() as connection:
        rows = {
            row[0]: row[1:]
            for row in connection.exec_driver_sql(
                "SELECT id, operational_attempt_count, held_at IS NOT NULL, hold_reason, attempt_token "
                "FROM submission_judgments"
            )
        }
    assert rows["queued"] == (2, 0, None, None)
    assert rows["retried"] == (2, 0, None, "tok")
    assert rows["unknown"] == (0, 1, "budget_unknown", None)
    assert rows["done"] == (0, 0, None, None)

    with engine.connect() as connection:
        checkpoints = dict(
            connection.exec_driver_sql("SELECT id, last_progress_at IS NOT NULL FROM submission_judgments").all()
        )
    # Live, unheld work gets a full grace period; held and terminal rows get no checkpoint.
    assert checkpoints == {"queued": 1, "retried": 1, "unknown": 0, "done": 0}


def test_downgrade_removes_columns_and_index_and_keeps_rows(tmp_path: Path) -> None:
    """The round trip leaves the original table and its rows intact."""
    engine = create_engine(f"sqlite:///{tmp_path / 'recovery.sqlite3'}")
    _seed(engine)
    _run(engine, "upgrade")

    _run(engine, "downgrade")

    assert not (_NEW_COLUMNS & {item["name"] for item in inspect(engine).get_columns("submission_judgments")})
    assert "ix_submission_judgments_recoverable" not in {
        item["name"] for item in inspect(engine).get_indexes("submission_judgments")
    }
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM submission_judgments").scalar() == 4
