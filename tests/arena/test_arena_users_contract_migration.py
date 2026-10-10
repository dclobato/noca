#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Upgrade/downgrade coverage for the contract migration that drops the moved arena_users columns.

The migration runs inside a scratch PostgreSQL schema that is rolled back, so the shared test database is
never altered, plus on SQLite for environments without PostgreSQL.
"""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import ModuleType

import pytest
import pytest_asyncio
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, create_engine, inspect
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from arena.config import settings

_MIGRATION = (
    Path(__file__).resolve().parents[2] / "migrations/versions/202610100001_drop_migrated_arena_users_columns.py"
)
_OLD_COLUMNS = {
    "user_rating",
    "solved_problems",
    "dta_rating_update",
    "current_streak",
    "longest_streak",
    "last_ac_date",
    "ultimo_login",
    "ultimo_otp",
    "session_version",
    "precisa_trocar_senha",
    "dta_marcacao_troca_senha",
    "ai_backend_credits",
}
_TIMESTAMP = "TIMESTAMP WITH TIME ZONE"

#: Pre-contract shape: arena_users still carries the stale copies next to the three state tables.
_DDL = (
    "CREATE TABLE arena_users ("
    "id VARCHAR(36) PRIMARY KEY, nome VARCHAR(120) NOT NULL, "
    f"ultimo_login {_TIMESTAMP}, ai_backend_credits INTEGER NOT NULL DEFAULT 0, ultimo_otp VARCHAR(6), "
    f"precisa_trocar_senha BOOLEAN NOT NULL DEFAULT false, dta_marcacao_troca_senha {_TIMESTAMP}, "
    f"session_version INTEGER NOT NULL DEFAULT 0, dta_rating_update {_TIMESTAMP}, "
    "user_rating INTEGER DEFAULT 0, solved_problems INTEGER DEFAULT 0, current_streak INTEGER NOT NULL DEFAULT 0, "
    "longest_streak INTEGER NOT NULL DEFAULT 0, last_ac_date DATE)",
    "CREATE TABLE arena_user_ratings (user_id VARCHAR(36) PRIMARY KEY, "
    f"dta_rating_update {_TIMESTAMP}, user_rating INTEGER, solved_problems INTEGER, "
    "current_streak INTEGER NOT NULL, longest_streak INTEGER NOT NULL, last_ac_date DATE)",
    "CREATE TABLE arena_user_auth_state (user_id VARCHAR(36) PRIMARY KEY, "
    f"ultimo_login {_TIMESTAMP}, ultimo_otp VARCHAR(6), session_version INTEGER NOT NULL, "
    f"precisa_trocar_senha BOOLEAN NOT NULL, dta_marcacao_troca_senha {_TIMESTAMP})",
    "CREATE TABLE arena_user_ai_credits (user_id VARCHAR(36) PRIMARY KEY, ai_backend_credits INTEGER NOT NULL)",
)

Scenario = Callable[[Connection], None]
Runner = Callable[[Scenario], Awaitable[None]]


def _load() -> ModuleType:
    """Load the contract migration module by path."""
    spec = importlib.util.spec_from_file_location("arena_users_contract_migration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(connection: Connection, direction: str) -> None:
    """Execute the real migration body through Alembic operations on ``connection``."""
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), direction)()


def _columns(connection: Connection) -> set[str]:
    """Return the current arena_users column names."""
    return {item["name"] for item in inspect(connection).get_columns("arena_users")}


def _seed(connection: Connection, *, with_auth_state: bool = True) -> None:
    """Create the pre-contract tables with one user whose old columns are deliberately stale."""
    for statement in _DDL:
        connection.exec_driver_sql(statement)
    connection.exec_driver_sql(
        "INSERT INTO arena_users (id, nome, session_version, ai_backend_credits, user_rating, current_streak) "
        "VALUES ('u1', 'Ana', 1, 5, 100, 2)"
    )
    connection.exec_driver_sql("INSERT INTO arena_user_ratings VALUES ('u1', NULL, 900, 40, 7, 9, '2026-10-01')")
    if with_auth_state:
        connection.exec_driver_sql("INSERT INTO arena_user_auth_state VALUES ('u1', NULL, '654321', 42, true, NULL)")
    connection.exec_driver_sql("INSERT INTO arena_user_ai_credits VALUES ('u1', 77)")


def _scenario_upgrade_drops_the_old_columns(connection: Connection) -> None:
    _seed(connection)
    _run(connection, "upgrade")
    assert _columns(connection) == {"id", "nome"}
    assert connection.exec_driver_sql("SELECT id, nome FROM arena_users").all() == [("u1", "Ana")]
    assert connection.exec_driver_sql("SELECT session_version FROM arena_user_auth_state").scalar() == 42


def _scenario_upgrade_refuses_a_user_without_state(connection: Connection) -> None:
    _seed(connection, with_auth_state=False)
    with pytest.raises(RuntimeError, match="arena_user_auth_state"):
        _run(connection, "upgrade")
    assert _columns(connection) >= _OLD_COLUMNS


def _scenario_downgrade_restores_current_values(connection: Connection) -> None:
    _seed(connection)
    _run(connection, "upgrade")
    _run(connection, "downgrade")

    assert _columns(connection) >= _OLD_COLUMNS
    row = connection.exec_driver_sql(
        "SELECT session_version, ultimo_otp, precisa_trocar_senha, ai_backend_credits, user_rating, "
        "solved_problems, current_streak, longest_streak FROM arena_users WHERE id = 'u1'"
    ).one()
    # The values come from the three tables, not from the stale pre-contract copies (1, 5, 100, 2).
    assert tuple(row) == (42, "654321", True, 77, 900, 40, 7, 9)
    assert connection.exec_driver_sql("SELECT ai_backend_credits FROM arena_user_ai_credits").scalar() == 77


def _downgrade_refuses_when_state_is_missing(table: str) -> Scenario:
    """Build a scenario where a row vanished from ``table`` after the upgrade and the downgrade must abort."""

    def scenario(connection: Connection) -> None:
        _seed(connection)
        _run(connection, "upgrade")
        connection.exec_driver_sql(f"DELETE FROM {table} WHERE user_id = 'u1'")  # noqa: S608
        with pytest.raises(RuntimeError, match=table):
            _run(connection, "downgrade")
        # Defaults must never be written: a restored session_version of 0 could revalidate a revoked JWT.
        assert not (_OLD_COLUMNS & _columns(connection))

    scenario.__name__ = f"_scenario_downgrade_refuses_missing_{table.removeprefix('arena_user_')}"
    return scenario


_SCENARIOS = [
    _scenario_upgrade_drops_the_old_columns,
    _scenario_upgrade_refuses_a_user_without_state,
    _scenario_downgrade_restores_current_values,
    *(
        _downgrade_refuses_when_state_is_missing(table)
        for table in ("arena_user_ratings", "arena_user_auth_state", "arena_user_ai_credits")
    ),
]


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def runner(request: pytest.FixtureRequest) -> AsyncIterator[Runner]:
    """Yield a callable that runs a scenario against a throwaway SQLite or rolled-back PostgreSQL schema."""
    if request.param == "sqlite":
        engine = create_engine("sqlite://")

        async def run_sqlite(scenario: Scenario) -> None:
            with engine.begin() as connection:
                scenario(connection)

        yield run_sqlite
        engine.dispose()
        return

    async_engine = create_async_engine(settings.db_url, poolclass=NullPool)
    schema = f"contract_{uuid.uuid4().hex}"

    async def run_postgresql(scenario: Scenario) -> None:
        try:
            connection = await async_engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise their own unwrapped errors
            pytest.skip(f"PostgreSQL is unavailable for tests: {exc}")
        try:
            transaction = await connection.begin()
            await connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
            # Only the scratch schema is visible, so the real arena_* tables can never be touched.
            await connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
            try:
                await connection.run_sync(scenario)
            finally:
                await transaction.rollback()
        finally:
            await connection.close()

    yield run_postgresql
    await async_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", _SCENARIOS, ids=lambda item: item.__name__.removeprefix("_scenario_"))
async def test_contract_migration(runner: Runner, scenario: Scenario) -> None:
    """Each contract-migration scenario holds on SQLite and on a real PostgreSQL schema."""
    await runner(scenario)
