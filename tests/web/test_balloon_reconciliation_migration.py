#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Verify the balloon migration with existing SQLite rows and enforced foreign keys."""

import json
from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from shared.contest_events import ContestEventKind
from tests.web.test_contest_events_migration import _engine, _insert_event, _run

MIGRATION = import_module("migrations.versions.202611300001_balloon_reconciliation")


def test_legacy_collections_keep_the_original_delivery_type() -> None:
    """Preserve audit links and backfill the old star collection."""
    engine = _engine()
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE tasks ADD COLUMN problem_id VARCHAR(36)")
        conn.exec_driver_sql("ALTER TABLE tasks ADD COLUMN team_id VARCHAR(36)")
        conn.exec_driver_sql("ALTER TABLE tasks ADD COLUMN type VARCHAR(32)")
        conn.exec_driver_sql("ALTER TABLE tasks ADD COLUMN created_at TIMESTAMP")
        conn.exec_driver_sql("ALTER TABLE tasks ADD COLUMN balloon_revoked BOOLEAN DEFAULT FALSE")
        conn.exec_driver_sql(
            "INSERT INTO tasks VALUES ('old-star', 'ref', 'ref', 'FIRST_BALLOON', '2026-11-29 10:00:00', TRUE), "
            "('collect-star', 'ref', 'ref', 'REVOKE_BALLOON', '2026-11-29 10:00:01', FALSE)"
        )
    _run(engine, "upgrade")
    with engine.begin() as conn:
        _insert_event(conn, "revoke")
        conn.exec_driver_sql(
            "UPDATE contest_events SET kind='BALLOON_REVOKED', task_id='collect-star', payload=? WHERE id='revoke'",
            (json.dumps({"staff": {"task": {"task_type": "REVOKE_BALLOON"}}, "public": {}}),),
        )
        conn.exec_driver_sql("UPDATE submission_judgment_audit SET contest_event_id='revoke' WHERE id='legacy'")

    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        MIGRATION.upgrade()
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("SELECT retrieval_delivery_id FROM tasks WHERE id='collect-star'").scalar() == (
            "old-star"
        )
        payload = json.loads(conn.exec_driver_sql("SELECT payload FROM contest_events WHERE id='revoke'").scalar())
        assert payload["staff"]["task"]["balloon_type"] == "FIRST_BALLOON"
        assert conn.exec_driver_sql("SELECT contest_event_id FROM submission_judgment_audit").scalar() == "revoke"
        assert {*MIGRATION._PREVIOUS_KINDS, MIGRATION._ADJUSTED} == {kind.value for kind in ContestEventKind}
    with (
        pytest.raises(RuntimeError, match="discard"),
        engine.begin() as conn,
        Operations.context(MigrationContext.configure(conn)),
    ):
        MIGRATION.downgrade()
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM tasks WHERE id='old-star'")
        assert conn.exec_driver_sql("SELECT retrieval_delivery_id FROM tasks WHERE id='collect-star'").scalar() is None
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        MIGRATION.downgrade()
        assert conn.exec_driver_sql("SELECT contest_event_id FROM submission_judgment_audit").scalar() == "revoke"
        assert conn.exec_driver_sql("SELECT task_id FROM contest_events WHERE id='revoke'").scalar() == "collect-star"
        columns = conn.exec_driver_sql("PRAGMA table_info(tasks)").mappings()
        assert "retrieval_delivery_id" not in {column["name"] for column in columns}
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
