#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round trip of the problem-set language policy migration (issue #316).

Runs the real ``upgrade()`` and ``downgrade()`` bodies: every existing set starts
in ``ALL`` mode without a materialised selection, the CHECK constraint rejects any
other mode, and a downgrade removes both the column and the selection table.
"""

from __future__ import annotations

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.exc import IntegrityError

_MIGRATION = "migrations.versions.202610150001_add_problem_set_language_policy"


def _run(engine: Engine, direction: str) -> None:
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(import_module(_MIGRATION), direction)()


def _engine() -> Engine:
    """Return a database holding the referenced tables as they were before this migration."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE languages (id VARCHAR(64) PRIMARY KEY, name VARCHAR(255) NOT NULL)")
        connection.exec_driver_sql(
            "CREATE TABLE arena_problem_sets (id VARCHAR(36) PRIMARY KEY, name VARCHAR(200) NOT NULL)"
        )
        connection.exec_driver_sql("INSERT INTO languages VALUES ('python3', 'Python 3'), ('c', 'C')")
        connection.exec_driver_sql("INSERT INTO arena_problem_sets VALUES ('s1', 'Week 1'), ('s2', 'Week 2')")
    return engine


def test_revision_chain() -> None:
    module = import_module(_MIGRATION)
    assert (module.revision, module.down_revision) == ("202610150001", "202610140001")


def test_upgrade_puts_every_existing_set_in_all_mode_without_a_selection() -> None:
    engine = _engine()
    _run(engine, "upgrade")
    with engine.begin() as connection:
        modes = dict(connection.exec_driver_sql("SELECT id, language_mode FROM arena_problem_sets").all())
        selections = connection.exec_driver_sql("SELECT COUNT(*) FROM arena_problem_set_languages").scalar()
    assert modes == {"s1": "ALL", "s2": "ALL"}
    assert selections == 0

    inspector = inspect(engine)
    assert inspector.get_pk_constraint("arena_problem_set_languages")["constrained_columns"] == [
        "problem_set_id",
        "language_id",
    ]
    assert {fk["referred_table"] for fk in inspector.get_foreign_keys("arena_problem_set_languages")} == {
        "arena_problem_sets",
        "languages",
    }


def test_check_constraint_rejects_unknown_modes_and_duplicate_selections() -> None:
    engine = _engine()
    _run(engine, "upgrade")
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.exec_driver_sql("UPDATE arena_problem_sets SET language_mode = 'SOME' WHERE id = 's1'")
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE arena_problem_sets SET language_mode = 'SELECTED' WHERE id = 's1'")
        connection.exec_driver_sql(
            "INSERT INTO arena_problem_set_languages (problem_set_id, language_id) VALUES ('s1', 'c')"
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO arena_problem_set_languages (problem_set_id, language_id) VALUES ('s1', 'c')"
        )


def test_downgrade_removes_the_column_and_the_table() -> None:
    engine = _engine()
    _run(engine, "upgrade")
    _run(engine, "downgrade")
    inspector = inspect(engine)
    assert "arena_problem_set_languages" not in inspector.get_table_names()
    assert "language_mode" not in {column["name"] for column in inspector.get_columns("arena_problem_sets")}
