#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round trip of the class-notice email outbox migration (issue #294, RT-02).

Runs the real ``upgrade()`` and ``downgrade()`` bodies and checks the table,
uniqueness, partial indexes and foreign-key actions against the shared schema.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.exc import IntegrityError

from shared.db_schema.arena import arena_class_announcement_email_outbox as table

_MIGRATION = (
    Path(__file__).resolve().parents[2] / "migrations/versions/202610110004_add_arena_class_notice_email_outbox.py"
)
_NAME = "arena_class_announcement_email_outbox"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("arena_class_notice_email_outbox_migration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine: Engine, direction: str) -> None:
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), direction)()


def _engine(tmp_path: Path) -> Engine:
    engine = create_engine(f"sqlite:///{tmp_path / 'outbox.sqlite3'}")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE arena_users (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE arena_class_announcements (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO arena_users (id) VALUES ('u1'), ('u2')")
        connection.exec_driver_sql("INSERT INTO arena_class_announcements (id) VALUES ('n1')")
    return engine


def _insert(job_id: str, user_id: str) -> str:
    return (
        "INSERT INTO arena_class_announcement_email_outbox "
        "(announcement_id, user_id, job_id, rate_key, to_email, subject, text_body, next_attempt_at, recover_until) "
        f"VALUES ('n1', '{user_id}', '{job_id}', 'class:c1', 'a@b.c', 's', 'b', "
        "'2026-10-11 10:00:00', '2026-10-11 11:00:00')"
    )


def test_revision_chain() -> None:
    module = _load()
    assert (module.revision, module.down_revision) == ("202610110004", "202610110003")


def test_upgrade_matches_the_shared_schema(tmp_path: Path) -> None:
    engine = _engine(tmp_path)

    _run(engine, "upgrade")

    inspector = inspect(engine)
    migrated = {column["name"]: column for column in inspector.get_columns(_NAME)}
    assert set(migrated) == {column.name for column in table.columns}
    for column in table.columns:
        assert migrated[column.name]["nullable"] == column.nullable, column.name
    assert {index["name"] for index in inspector.get_indexes(_NAME)} == {index.name for index in table.indexes}
    assert inspector.get_pk_constraint(_NAME)["constrained_columns"] == ["announcement_id", "user_id"]
    actions = {fk["referred_table"]: fk["options"].get("ondelete") for fk in inspector.get_foreign_keys(_NAME)}
    assert actions == {"arena_class_announcements": "CASCADE", "arena_users": "CASCADE"}


def test_job_id_and_pair_are_unique_and_defaults_apply(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _run(engine, "upgrade")
    with engine.begin() as connection:
        connection.exec_driver_sql(_insert("job-1", "u1"))
        defaults = connection.exec_driver_sql(
            "SELECT state, attempts, claim_token, completed_at, created_at IS NOT NULL "
            "FROM arena_class_announcement_email_outbox"
        ).one()
        assert tuple(defaults) == ("scheduled", 0, None, None, 1)
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.exec_driver_sql(_insert("job-2", "u1"))
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.exec_driver_sql(_insert("job-1", "u2"))


def test_downgrade_drops_the_table_and_is_repeatable(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _run(engine, "upgrade")

    _run(engine, "downgrade")
    assert _NAME not in inspect(engine).get_table_names()

    _run(engine, "upgrade")
    assert _NAME in inspect(engine).get_table_names()
