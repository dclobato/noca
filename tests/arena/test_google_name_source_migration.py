#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round trip of the Google name source migration (issue #281).

Runs the real ``upgrade()`` and ``downgrade()`` bodies: existing identities start
with the choice off, the CHECK constraint holds the backup invariant, and a
downgrade hands every account its typed name back before the columns go.
"""

from __future__ import annotations

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.exc import IntegrityError

from shared.db_schema.arena import arena_user_google_identities as table

_MIGRATION = "migrations.versions.202610120001_add_google_name_source"
_NEW_COLUMNS = {"google_name", "use_google_name", "manual_name"}
_TABLE = "arena_user_google_identities"


def _run(engine: Engine, direction: str) -> None:
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(import_module(_MIGRATION), direction)()


def _engine() -> Engine:
    """Return a database holding the two tables as they were before this migration."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE arena_users (id VARCHAR(36) PRIMARY KEY, nome VARCHAR(120) NOT NULL)")
        connection.exec_driver_sql(
            f"CREATE TABLE {_TABLE} (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL UNIQUE)"
        )
        connection.exec_driver_sql(
            "INSERT INTO arena_users VALUES ('following', 'Typed'), ('manual', 'Typed'), ('unlinked', 'Typed')"
        )
        connection.exec_driver_sql(f"INSERT INTO {_TABLE} VALUES ('i1', 'following'), ('i2', 'manual')")  # noqa: S608
    return engine


def _names(engine: Engine) -> dict[str, str]:
    with engine.begin() as connection:
        return {row[0]: row[1] for row in connection.exec_driver_sql("SELECT id, nome FROM arena_users")}


def test_revision_chain() -> None:
    module = import_module(_MIGRATION)
    assert (module.revision, module.down_revision) == ("202610120001", "202610110004")


def test_upgrade_matches_the_shared_schema_and_leaves_names_alone() -> None:
    engine = _engine()

    _run(engine, "upgrade")

    migrated = {column["name"]: column for column in inspect(engine).get_columns(_TABLE)}
    assert set(migrated) >= _NEW_COLUMNS
    for name in _NEW_COLUMNS:
        assert migrated[name]["nullable"] == table.c[name].nullable, name
        assert migrated[name]["type"].python_type is table.c[name].type.python_type, name
    assert {check["name"] for check in inspect(engine).get_check_constraints(_TABLE)} == {
        constraint.name for constraint in table.constraints if constraint.name and constraint.name.startswith("ck_")
    }
    with engine.begin() as connection:
        rows = connection.exec_driver_sql(
            f"SELECT google_name, use_google_name, manual_name FROM {_TABLE}"  # noqa: S608
        ).all()
    assert [tuple(row) for row in rows] == [(None, 0, None), (None, 0, None)]
    assert _names(engine) == {"following": "Typed", "manual": "Typed", "unlinked": "Typed"}


@pytest.mark.parametrize(
    "assignment",
    [
        "use_google_name = 1",
        "use_google_name = 1, manual_name = 'Typed'",
        "use_google_name = 1, google_name = 'Google'",
        "manual_name = 'Typed'",
    ],
)
def test_the_check_refuses_a_choice_and_backup_that_disagree(assignment: str) -> None:
    engine = _engine()
    _run(engine, "upgrade")

    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.exec_driver_sql(f"UPDATE {_TABLE} SET {assignment} WHERE id = 'i1'")  # noqa: S608


def test_downgrade_restores_manual_names_before_dropping_the_columns() -> None:
    engine = _engine()
    _run(engine, "upgrade")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"UPDATE {_TABLE} SET google_name = 'Google', use_google_name = 1, manual_name = 'Typed' "  # noqa: S608
            "WHERE id = 'i1'"
        )
        connection.exec_driver_sql(f"UPDATE {_TABLE} SET google_name = 'Other Google' WHERE id = 'i2'")  # noqa: S608
        connection.exec_driver_sql("UPDATE arena_users SET nome = 'Google' WHERE id = 'following'")
        connection.exec_driver_sql("UPDATE arena_users SET nome = 'Retyped' WHERE id = 'manual'")

    _run(engine, "downgrade")

    assert _names(engine) == {"following": "Typed", "manual": "Retyped", "unlinked": "Typed"}
    assert not _NEW_COLUMNS & {column["name"] for column in inspect(engine).get_columns(_TABLE)}
    assert inspect(engine).get_check_constraints(_TABLE) == []

    _run(engine, "upgrade")
    assert {column["name"] for column in inspect(engine).get_columns(_TABLE)} >= _NEW_COLUMNS
