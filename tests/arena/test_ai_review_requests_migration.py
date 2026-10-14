#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round trip of the AI review request migration (issue #298).

Runs the real ``upgrade()`` and ``downgrade()`` bodies against the tables as they
were before this revision, and checks the integrity rules the database owns: at
most one pending request per submission and one refund per request.
"""

from __future__ import annotations

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.exc import IntegrityError

from shared.db_schema.arena import arena_ai_review_requests as table

_MIGRATION = "migrations.versions.202610120002_add_arena_ai_review_requests"
_REQUESTS = "arena_ai_review_requests"


def _run(engine: Engine, direction: str) -> None:
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(import_module(_MIGRATION), direction)()


def _engine() -> Engine:
    """Return a database with the pre-migration tables and one legacy row of each kind."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE arena_users (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE arena_submissions (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql(
            "CREATE TABLE arena_ai_credit_transactions (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL, "
            "amount INTEGER NOT NULL, transaction_type VARCHAR(20) NOT NULL, submission_id VARCHAR(36))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE arena_ai_batch_jobs (id VARCHAR(36) PRIMARY KEY, submission_id VARCHAR(36) NOT NULL UNIQUE)"
        )
        connection.exec_driver_sql("INSERT INTO arena_users VALUES ('u1')")
        connection.exec_driver_sql("INSERT INTO arena_submissions VALUES ('s1')")
        connection.exec_driver_sql(
            "INSERT INTO arena_ai_credit_transactions VALUES ('t1', 'u1', -1, 'consumption', 's1')"
        )
        connection.exec_driver_sql("INSERT INTO arena_ai_batch_jobs VALUES ('b1', 's1')")
    return engine


def _insert_request(engine: Engine, request_id: str, status: str = "pending") -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"INSERT INTO {_REQUESTS} (id, submission_id, user_id, mode, key_source, status) "  # noqa: S608
            f"VALUES ('{request_id}', 's1', 'u1', 'batch', 'platform', '{status}')"
        )


def test_revision_chain() -> None:
    module = import_module(_MIGRATION)
    assert (module.revision, module.down_revision) == ("202610120002", "202610120001")


def test_upgrade_matches_the_shared_schema_and_keeps_legacy_rows() -> None:
    engine = _engine()

    _run(engine, "upgrade")

    inspector = inspect(engine)
    assert {c["name"] for c in inspector.get_columns(_REQUESTS)} == {c.name for c in table.columns}
    assert "request_id" in {c["name"] for c in inspector.get_columns("arena_ai_credit_transactions")}
    assert "request_id" in {c["name"] for c in inspector.get_columns("arena_ai_batch_jobs")}
    with engine.begin() as connection:
        legacy = connection.exec_driver_sql("SELECT id, request_id FROM arena_ai_credit_transactions").all()
        batch = connection.exec_driver_sql("SELECT id, request_id FROM arena_ai_batch_jobs").all()
    assert [tuple(r) for r in legacy] == [("t1", None)]
    assert [tuple(r) for r in batch] == [("b1", None)]


def test_one_pending_request_per_submission_but_history_is_free() -> None:
    engine = _engine()
    _run(engine, "upgrade")
    _insert_request(engine, "r1", "failed")
    _insert_request(engine, "r2", "pending")

    with pytest.raises(IntegrityError):
        _insert_request(engine, "r3", "pending")

    _insert_request(engine, "r4", "completed")


def test_at_most_one_refund_per_request() -> None:
    engine = _engine()
    _run(engine, "upgrade")
    _insert_request(engine, "r1")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO arena_ai_credit_transactions "
            "(id, user_id, amount, transaction_type, submission_id, request_id) "
            "VALUES ('c1', 'u1', -2, 'consumption', 's1', 'r1')"
        )
        connection.exec_driver_sql(
            "INSERT INTO arena_ai_credit_transactions "
            "(id, user_id, amount, transaction_type, submission_id, request_id) "
            "VALUES ('f1', 'u1', 2, 'refund', 's1', 'r1')"
        )

    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO arena_ai_credit_transactions "
            "(id, user_id, amount, transaction_type, submission_id, request_id) "
            "VALUES ('f2', 'u1', 2, 'refund', 's1', 'r1')"
        )


def test_downgrade_restores_the_previous_shape() -> None:
    engine = _engine()
    _run(engine, "upgrade")

    _run(engine, "downgrade")

    inspector = inspect(engine)
    assert _REQUESTS not in inspector.get_table_names()
    assert "request_id" not in {c["name"] for c in inspector.get_columns("arena_ai_credit_transactions")}
    assert "request_id" not in {c["name"] for c in inspector.get_columns("arena_ai_batch_jobs")}
    with engine.begin() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM arena_ai_credit_transactions").scalar() == 1
