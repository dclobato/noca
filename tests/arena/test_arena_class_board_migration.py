#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round trip of the class notice-board migration (issue #290, RT-02).

Runs the real ``upgrade()`` and ``downgrade()`` bodies and checks the tables,
uniqueness, indexes and foreign-key actions they create, plus their agreement
with the shared schema metadata.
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

from shared.db_schema.arena import arena_class_announcement_recipients, arena_class_announcements

_MIGRATION = Path(__file__).resolve().parents[2] / "migrations/versions/202610110003_add_arena_class_announcements.py"
_TABLES = {"arena_class_announcements", "arena_class_announcement_recipients"}


def _load() -> ModuleType:
    """Load the numeric migration module by path."""
    spec = importlib.util.spec_from_file_location("arena_class_announcements_migration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine: Engine, direction: str) -> None:
    """Execute the real migration body through Alembic operations."""
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), direction)()


def _engine(tmp_path: Path) -> Engine:
    """Create a database holding only the two parent tables the migration references."""
    engine = create_engine(f"sqlite:///{tmp_path / 'board.sqlite3'}")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE arena_users (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE arena_classes (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO arena_users (id) VALUES ('u1'), ('u2')")
        connection.exec_driver_sql("INSERT INTO arena_classes (id) VALUES ('c1')")
    return engine


def test_revision_chain() -> None:
    module = _load()
    assert (module.revision, module.down_revision) == ("202610110003", "202610110002")


def test_upgrade_creates_tables_matching_the_shared_schema(tmp_path: Path) -> None:
    engine = _engine(tmp_path)

    _run(engine, "upgrade")

    inspector = inspect(engine)
    assert set(inspector.get_table_names()) >= _TABLES
    for table in (arena_class_announcements, arena_class_announcement_recipients):
        migrated = {column["name"]: column for column in inspector.get_columns(table.name)}
        assert set(migrated) == {column.name for column in table.columns}
        for column in table.columns:
            assert migrated[column.name]["nullable"] == column.nullable, column.name
        assert {index["name"] for index in inspector.get_indexes(table.name)} == {index.name for index in table.indexes}
    assert inspector.get_pk_constraint("arena_class_announcement_recipients")["constrained_columns"] == [
        "announcement_id",
        "user_id",
    ]
    actions = {
        (table, fk["referred_table"]): fk["options"].get("ondelete")
        for table in _TABLES
        for fk in inspector.get_foreign_keys(table)
    }
    assert actions == {
        ("arena_class_announcements", "arena_classes"): "CASCADE",
        ("arena_class_announcement_recipients", "arena_class_announcements"): "CASCADE",
        ("arena_class_announcement_recipients", "arena_users"): "CASCADE",
    }
    # The author is an opaque id: the notice table has no foreign key to arena_users.
    pending = next(
        index
        for index in inspector.get_indexes("arena_class_announcement_recipients")
        if index["name"] == "ix_arena_class_announcement_recipients_pending"
    )
    assert pending["column_names"] == ["user_id"]


def test_recipient_pair_is_unique_and_cascades(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _run(engine, "upgrade")
    insert_notice = (
        "INSERT INTO arena_class_announcements (id, class_id, title, body, published_by_id, published_by_label) "
        "VALUES ('n1', 'c1', 't', 'b', 'gone-author', 'Author')"
    )
    insert_recipient = "INSERT INTO arena_class_announcement_recipients (announcement_id, user_id) VALUES ('n1', '{}')"
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.exec_driver_sql(insert_notice)
        connection.exec_driver_sql(insert_recipient.format("u1"))
        connection.exec_driver_sql(insert_recipient.format("u2"))
        defaults = connection.exec_driver_sql(
            "SELECT required, first_viewed_at, acknowledged_at, added_at IS NOT NULL "
            "FROM arena_class_announcement_recipients WHERE user_id = 'u1'"
        ).one()
        assert tuple(defaults) == (0, None, None, 1)
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.exec_driver_sql(insert_recipient.format("u1"))
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.exec_driver_sql("DELETE FROM arena_users WHERE id = 'u1'")
        remaining = connection.exec_driver_sql("SELECT user_id FROM arena_class_announcement_recipients").all()
        assert [row[0] for row in remaining] == ["u2"]
        assert connection.exec_driver_sql("SELECT count(*) FROM arena_class_announcements").scalar() == 1


def test_downgrade_removes_both_tables_and_can_be_reapplied(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _run(engine, "upgrade")

    _run(engine, "downgrade")

    assert not set(inspect(engine).get_table_names()) & _TABLES
    _run(engine, "upgrade")
    assert set(inspect(engine).get_table_names()) >= _TABLES
