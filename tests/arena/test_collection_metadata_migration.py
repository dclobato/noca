#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Round-trip the single collection metadata migration on PostgreSQL."""

from importlib import import_module

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.arena.test_problem_search_postgresql import postgres_search_session  # noqa: F401


async def test_collection_migration_preserves_identity_and_membership(
    postgres_search_session: AsyncSession,  # noqa: F811
) -> None:
    """Validate defaults, logo pairing and FK-preserving downgrade on legacy rows."""
    migration = import_module("migrations.versions.202610230002_collection_metadata")
    assert migration.down_revision == "202610230001"

    def verify(connection: Connection) -> None:
        """Execute the real migration against isolated temporary tables."""
        connection.exec_driver_sql(
            "CREATE TEMP TABLE arena_collections (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
            "slug TEXT NOT NULL) ON COMMIT DROP"
        )
        connection.exec_driver_sql(
            "CREATE TEMP TABLE collection_migration_problems (id TEXT PRIMARY KEY, collection_id TEXT "
            "REFERENCES arena_collections(id) ON DELETE SET NULL) ON COMMIT DROP"
        )
        connection.exec_driver_sql("INSERT INTO arena_collections VALUES ('c1', 'Event', 'event')")
        connection.exec_driver_sql("INSERT INTO collection_migration_problems VALUES ('p1', 'c1')")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert "has_logo" not in {column["name"] for column in inspect(connection).get_columns("arena_collections")}
            assert connection.exec_driver_sql(
                "SELECT id, name, slug, description, url, logo_base64, logo_thumbnail_base64, logo_mime "
                "FROM arena_collections"
            ).one() == ("c1", "Event", "event", "", None, None, None, None)
            connection.exec_driver_sql(
                "UPDATE arena_collections SET description='Reference', url='https://example.org', "
                "logo_base64='image', logo_mime='image/png', logo_thumbnail_base64='thumb'"
            )
            for update in ["logo_base64=NULL", "logo_mime=NULL"]:
                with pytest.raises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(f"UPDATE arena_collections SET {update}")
            migration.downgrade()
            assert {column["name"] for column in inspect(connection).get_columns("arena_collections")} == {
                "id",
                "name",
                "slug",
            }
            assert connection.exec_driver_sql("SELECT * FROM arena_collections").one() == ("c1", "Event", "event")
            assert connection.exec_driver_sql("SELECT * FROM collection_migration_problems").one() == ("p1", "c1")
            migration.upgrade()
            assert connection.exec_driver_sql("SELECT description FROM arena_collections").scalar_one() == ""
        assert connection.exec_driver_sql("SELECT * FROM collection_migration_problems").one() == ("p1", "c1")
        connection.exec_driver_sql("DELETE FROM arena_collections WHERE id='c1'")
        assert connection.exec_driver_sql("SELECT * FROM collection_migration_problems").one() == ("p1", None)

    connection = await postgres_search_session.connection()
    await connection.run_sync(verify)
