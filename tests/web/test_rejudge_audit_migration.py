#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run the real additive migration and downgrade with SQLite foreign keys."""

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

MIGRATION = "migrations.versions.202610290001_rejudge_request_audit"


def test_real_migration_roundtrip_and_constraints() -> None:
    """Legacy rows survive, identities are exclusive, deleted references clear."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        for table in ("users", "uber_admins", "submission_judgments", "problem_limit_change_batches"):
            conn.exec_driver_sql(f"CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE submission_judgment_audit (id VARCHAR(36) PRIMARY KEY, "
            "actor_user_id VARCHAR(36) REFERENCES users(id) ON DELETE SET NULL)"
        )
        conn.exec_driver_sql("INSERT INTO submission_judgment_audit VALUES ('legacy', NULL)")
        for table in ("users", "uber_admins", "submission_judgments", "problem_limit_change_batches"):
            conn.exec_driver_sql(f"INSERT INTO {table} VALUES ('ref')")
    module = import_module(MIGRATION)
    assert module.down_revision == "202610280001"
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.upgrade()
        assert (
            conn.exec_driver_sql("SELECT request_origin FROM submission_judgment_audit WHERE id='legacy'").scalar()
            is None
        )
        conn.exec_driver_sql(
            "INSERT INTO submission_judgment_audit "
            "(id, actor_uberadmin_id, related_judgment_id, source_batch_id, request_origin) "
            "VALUES ('new', 'ref', 'ref', 'ref', 'limit_change_batch')"
        )
    indexes = {index["name"] for index in inspect(engine).get_indexes("submission_judgment_audit")}
    assert indexes == {
        f"ix_submission_judgment_audit_{column}"
        for column in ("actor_uberadmin_id", "related_judgment_id", "source_batch_id")
    }
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("UPDATE submission_judgment_audit SET actor_user_id='ref' WHERE id='new'")
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("UPDATE submission_judgment_audit SET request_origin='invalid' WHERE id='new'")
    with engine.begin() as conn:
        for table in ("uber_admins", "submission_judgments", "problem_limit_change_batches"):
            conn.exec_driver_sql(f"DELETE FROM {table}")
        row = conn.exec_driver_sql(
            "SELECT actor_uberadmin_id, related_judgment_id, source_batch_id, request_origin "
            "FROM submission_judgment_audit WHERE id='new'"
        ).one()
        assert tuple(row) == (None, None, None, "limit_change_batch")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.downgrade()
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM submission_judgment_audit").scalar() == 2
    assert {col["name"] for col in inspect(engine).get_columns("submission_judgment_audit")} == {"id", "actor_user_id"}
