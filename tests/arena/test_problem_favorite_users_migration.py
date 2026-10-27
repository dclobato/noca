#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Round-trip the cached favorite-count migration on PostgreSQL."""

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.arena.test_problem_search_postgresql import postgres_search_session  # noqa: F401


async def test_favorite_users_migration_backfills_and_reverts(
    postgres_search_session: AsyncSession,  # noqa: F811
) -> None:
    """Backfill existing rating rows from favorites, reject negatives, and drop cleanly."""
    migration = import_module("migrations.versions.202610250001_add_problem_favorite_users")
    assert migration.down_revision == "202610230002"

    def verify(connection: Connection) -> None:
        """Execute the real migration against temporary tables that shadow the real ones."""
        connection.exec_driver_sql(
            "CREATE TEMP TABLE arena_problem_ratings (problem_id TEXT PRIMARY KEY, rating INTEGER NOT NULL) "
            "ON COMMIT DROP"
        )
        connection.exec_driver_sql(
            "CREATE TEMP TABLE arena_problem_favorites (user_id TEXT, problem_id TEXT, "
            "PRIMARY KEY (user_id, problem_id)) ON COMMIT DROP"
        )
        connection.exec_driver_sql("INSERT INTO arena_problem_ratings VALUES ('p1', 50), ('p2', 50)")
        # p3 has favorites but no rating row yet: the next rating cycle creates it.
        connection.exec_driver_sql(
            "INSERT INTO arena_problem_favorites VALUES ('u1', 'p1'), ('u2', 'p1'), ('u1', 'p3')"
        )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert connection.exec_driver_sql(
                "SELECT problem_id, favorite_users FROM arena_problem_ratings ORDER BY problem_id"
            ).all() == [("p1", 2), ("p2", 0)]
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE arena_problem_ratings SET favorite_users = -1")
            migration.downgrade()
            columns = {column["name"] for column in inspect(connection).get_columns("arena_problem_ratings")}
            assert columns == {"problem_id", "rating"}
            assert connection.exec_driver_sql("SELECT count(*) FROM arena_problem_favorites").scalar_one() == 3

    connection = await postgres_search_session.connection()
    await connection.run_sync(verify)
