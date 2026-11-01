#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run the real failure-recovery migration upgrade and downgrade with SQLite foreign keys."""

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

MIGRATION = "migrations.versions.202610300002_add_judgment_recovery_batches"
PARENTS = ("contests", "users", "uber_admins", "submissions", "submission_judgments")


def test_real_migration_roundtrip_and_constraints() -> None:
    """The batch tables and audit link are created, constrained and removed again."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        for table in PARENTS:
            conn.exec_driver_sql(f"CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY)")
            conn.exec_driver_sql(f"INSERT INTO {table} VALUES ('ref')")
        conn.exec_driver_sql(
            "CREATE TABLE submission_judgment_audit (id VARCHAR(36) PRIMARY KEY, request_origin VARCHAR(24), "
            "CONSTRAINT ck_judgment_audit_origin CHECK "
            "(request_origin IS NULL OR request_origin IN ('individual', 'limit_change_batch')))"
        )
        conn.exec_driver_sql("INSERT INTO submission_judgment_audit VALUES ('legacy', 'individual')")
    module = import_module(MIGRATION)
    assert module.down_revision == "202610300001"
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.upgrade()
        conn.exec_driver_sql(
            "INSERT INTO judgment_recovery_batches (id, contest_id, selection_mode, filters) "
            "VALUES ('b', 'ref', 'rows', '{}')"
        )
        conn.exec_driver_sql(
            "INSERT INTO judgment_recovery_batch_items (id, batch_id, submission_id, origin_judgment_id, "
            "observed_condition) VALUES ('i', 'b', 'ref', 'ref', 'FAILED')"
        )
        conn.exec_driver_sql(
            "INSERT INTO submission_judgment_audit (id, request_origin, recovery_batch_id) "
            "VALUES ('new', 'failure_recovery_batch', 'b')"
        )
    assert "ix_submission_judgment_audit_recovery_batch_id" in {
        index["name"] for index in inspect(engine).get_indexes("submission_judgment_audit")
    }
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO judgment_recovery_batch_items (id, batch_id, submission_id, origin_judgment_id, "
            "observed_condition) VALUES ('dup', 'b', 'ref', 'ref', 'HELD')"
        )
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("UPDATE judgment_recovery_batches SET status='bogus' WHERE id='b'")
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("UPDATE submission_judgment_audit SET request_origin='invalid' WHERE id='new'")
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM judgment_recovery_batches")
        row = conn.exec_driver_sql(
            "SELECT recovery_batch_id, request_origin FROM submission_judgment_audit WHERE id='new'"
        ).one()
        assert tuple(row) == (None, "failure_recovery_batch")
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM judgment_recovery_batch_items").scalar() == 0
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.downgrade()
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM submission_judgment_audit").scalar() == 2
        assert (
            conn.exec_driver_sql("SELECT request_origin FROM submission_judgment_audit WHERE id='new'").scalar()
            == "individual"
        )
    inspector = inspect(engine)
    assert "judgment_recovery_batches" not in inspector.get_table_names()
    assert {col["name"] for col in inspector.get_columns("submission_judgment_audit")} == {"id", "request_origin"}
