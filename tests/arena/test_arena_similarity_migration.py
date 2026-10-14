#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLite round trip of the Arena similarity results migration (issue #303).

Runs the real ``upgrade()`` and ``downgrade()`` bodies and checks the tables,
constraints, indexes and foreign-key actions against the shared schema.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, event, inspect
from sqlalchemy.exc import IntegrityError

from shared.db_schema.arena import arena_similarity_pairs, arena_similarity_runs

_MIGRATION = Path(__file__).resolve().parents[2] / "migrations/versions/202610130001_add_arena_similarity_results.py"
_RUN_COLUMNS = (
    "problem_set_id, status, generation, membership_frozen_at, started_at, finished_at, dolos_version, "
    "engine_adapter_version, engine_parameters, analyzed_submission_count, unsupported_submission_count, "
    "uncomparable_submission_count, failure_code, failure_message"
)
_TIMES = "'2026-10-13 10:00:00', '2026-10-13 10:00:01', '2026-10-13 10:00:02'"
_COMPLETED = f"'s1', 'completed', 'g', {_TIMES}, '2.9.3', 1, '{{}}', 3, 0, 0, NULL, NULL"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("arena_similarity_results_migration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine: Engine, direction: str) -> None:
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), direction)()


def _engine(tmp_path: Path) -> Engine:
    engine = create_engine(f"sqlite:///{tmp_path / 'similarity.sqlite3'}")
    event.listen(engine, "connect", lambda connection, _record: connection.execute("PRAGMA foreign_keys=ON"))
    with engine.begin() as connection:
        for statement in (
            "CREATE TABLE arena_users (id VARCHAR(36) PRIMARY KEY)",
            "CREATE TABLE arena_problems (id VARCHAR(36) PRIMARY KEY)",
            "CREATE TABLE arena_submissions (id VARCHAR(36) PRIMARY KEY)",
            "CREATE TABLE arena_problem_sets (id VARCHAR(36) PRIMARY KEY, name VARCHAR(200))",
            "CREATE TABLE arena_problem_set_membership_snapshots (problem_set_id VARCHAR(36), "
            "snapshot_problem_key VARCHAR(36), PRIMARY KEY (problem_set_id, snapshot_problem_key))",
            "INSERT INTO arena_users (id) VALUES ('ua'), ('ub'), ('uc')",
            "INSERT INTO arena_problems (id) VALUES ('p1')",
            "INSERT INTO arena_submissions (id) VALUES ('sa'), ('sb'), ('sc')",
            "INSERT INTO arena_problem_sets (id, name) VALUES ('s1', 'old set')",
            "INSERT INTO arena_problem_set_membership_snapshots VALUES ('s1', 'p1')",
        ):
            connection.exec_driver_sql(statement)
    return engine


def _insert_run(values: str) -> str:
    return f"INSERT INTO arena_similarity_runs ({_RUN_COLUMNS}) VALUES ({values})"


def _insert_pair(low: str, high: str, score: str, problem: str = "p1") -> str:
    return (
        "INSERT INTO arena_similarity_pairs (problem_set_id, problem_id, user_low_id, user_high_id, score, "
        f"submission_low_id, submission_high_id) VALUES ('s1', '{problem}', '{low}', '{high}', {score}, 'sa', 'sb')"
    )


def _rejected(engine: Engine, statement: str) -> None:
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.exec_driver_sql(statement)


def test_revision_chain() -> None:
    module = _load()
    assert (module.revision, module.down_revision) == ("202610130001", "202610120002")


def test_upgrade_matches_the_shared_schema_and_keeps_existing_sets(tmp_path: Path) -> None:
    engine = _engine(tmp_path)

    _run(engine, "upgrade")

    inspector = inspect(engine)
    for table in (arena_similarity_runs, arena_similarity_pairs):
        migrated = {column["name"]: column for column in inspector.get_columns(table.name)}
        assert set(migrated) == {column.name for column in table.columns}
        for column in table.columns:
            assert migrated[column.name]["nullable"] == column.nullable, column.name
        assert {index["name"] for index in inspector.get_indexes(table.name)} == {index.name for index in table.indexes}
        assert inspector.get_pk_constraint(table.name)["constrained_columns"] == [
            column.name for column in table.primary_key.columns
        ]
    run_actions = {
        fk["referred_table"]: fk["options"].get("ondelete")
        for fk in inspector.get_foreign_keys(arena_similarity_runs.name)
    }
    assert run_actions == {"arena_problem_sets": "CASCADE"}
    pair_actions = {
        (fk["referred_table"], tuple(fk["constrained_columns"])): fk["options"].get("ondelete")
        for fk in inspector.get_foreign_keys(arena_similarity_pairs.name)
    }
    assert pair_actions == {
        ("arena_similarity_runs", ("problem_set_id",)): "CASCADE",
        ("arena_problems", ("problem_id",)): "CASCADE",
        ("arena_users", ("user_low_id",)): "CASCADE",
        ("arena_users", ("user_high_id",)): "CASCADE",
        ("arena_submissions", ("submission_low_id",)): "CASCADE",
        ("arena_submissions", ("submission_high_id",)): "CASCADE",
        ("arena_problem_set_membership_snapshots", ("problem_set_id", "problem_id")): "CASCADE",
    }
    with engine.begin() as connection:
        assert connection.exec_driver_sql("SELECT closure_generation FROM arena_problem_sets").scalar_one() == 0


def test_run_constraints(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _run(engine, "upgrade")

    _rejected(engine, _insert_run(f"'s1', 'running', 'g', {_TIMES}, '2.9.3', 1, '{{}}', 3, 0, 0, NULL, NULL"))
    _rejected(engine, _insert_run(f"'s1', 'completed', 'g', {_TIMES}, NULL, NULL, NULL, 3, 0, 0, NULL, NULL"))
    _rejected(engine, _insert_run(f"'s1', 'completed', 'g', {_TIMES}, '2.9.3', 1, '{{}}', 3, 0, 0, 'E', 'm'"))
    _rejected(engine, _insert_run(f"'s1', 'failed', 'g', {_TIMES}, NULL, NULL, NULL, 3, 0, 0, NULL, NULL"))
    _rejected(engine, _insert_run(f"'s1', 'failed', 'g', {_TIMES}, NULL, NULL, NULL, 3, -1, 0, 'E', 'm'"))
    _rejected(engine, _insert_run(f"'missing', 'failed', 'g', {_TIMES}, NULL, NULL, NULL, 3, 0, 0, 'E', 'm'"))
    with engine.begin() as connection:
        connection.exec_driver_sql(_insert_run(f"'s1', 'failed', 'g', {_TIMES}, NULL, NULL, NULL, 3, 0, 0, 'E', 'm'"))
    _rejected(engine, _insert_run(_COMPLETED))


def test_pair_constraints(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _run(engine, "upgrade")

    _rejected(engine, _insert_pair("ua", "ub", "0.5"))  # no run yet
    with engine.begin() as connection:
        connection.exec_driver_sql(_insert_run(_COMPLETED))
        connection.exec_driver_sql(_insert_pair("ua", "ub", "0"))
        connection.exec_driver_sql(_insert_pair("ua", "uc", "1"))
    _rejected(engine, _insert_pair("ua", "ub", "0.5"))  # duplicate
    _rejected(engine, _insert_pair("ub", "ub", "0.5"))  # diagonal
    _rejected(engine, _insert_pair("ub", "uc", "1.01"))
    _rejected(engine, _insert_pair("ub", "uc", "-0.01"))
    _rejected(engine, _insert_pair("ub", "uc", "0.5", problem="p2"))  # outside the frozen composition
    _rejected(engine, _insert_pair("ub", "ux", "0.5"))  # unknown user


def test_deleting_the_run_or_the_set_removes_the_pairs(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _run(engine, "upgrade")
    with engine.begin() as connection:
        connection.exec_driver_sql(_insert_run(_COMPLETED))
        connection.exec_driver_sql(_insert_pair("ua", "ub", "0.5"))
        connection.exec_driver_sql("DELETE FROM arena_problem_sets WHERE id = 's1'")
        assert connection.exec_driver_sql("SELECT count(*) FROM arena_similarity_runs").scalar_one() == 0
        assert connection.exec_driver_sql("SELECT count(*) FROM arena_similarity_pairs").scalar_one() == 0


def test_downgrade_drops_everything_and_is_repeatable(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    _run(engine, "upgrade")

    _run(engine, "downgrade")
    inspector = inspect(engine)
    assert not {arena_similarity_runs.name, arena_similarity_pairs.name} & set(inspector.get_table_names())
    assert "closure_generation" not in {column["name"] for column in inspector.get_columns("arena_problem_sets")}

    _run(engine, "upgrade")
    assert arena_similarity_pairs.name in inspect(engine).get_table_names()
