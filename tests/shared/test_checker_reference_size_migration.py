#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exercise the private reference metadata migration against SQLite."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect


def test_checker_reference_size_migration_preserves_rows_and_caches() -> None:
    """Add and drop the nullable field without altering existing data."""
    path = Path(__file__).resolve().parents[2] / "migrations/versions/202611280001_checker_case_reference.py"
    spec = spec_from_file_location("checker_reference_size_migration", path)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    tables = ("test_cases", "arena_test_cases")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE problems (public_export_generation INTEGER NOT NULL)")
        connection.exec_driver_sql("CREATE TABLE arena_problems (public_export_generation INTEGER NOT NULL)")
        connection.exec_driver_sql("INSERT INTO problems VALUES (4)")
        connection.exec_driver_sql("INSERT INTO arena_problems VALUES (8)")
        for table in tables:
            connection.exec_driver_sql(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, output_size_bytes INTEGER)")
            connection.exec_driver_sql(f"INSERT INTO {table} VALUES ('case-id', 17)")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            for table in tables:
                assert connection.exec_driver_sql(f"SELECT * FROM {table}").one() == ("case-id", 17, None)
                connection.exec_driver_sql(f"UPDATE {table} SET reference_size_bytes = 0")
            migration.downgrade()
        for table in tables:
            assert "reference_size_bytes" not in {column["name"] for column in inspect(connection).get_columns(table)}
            assert connection.exec_driver_sql(f"SELECT * FROM {table}").one() == ("case-id", 17)
        assert connection.exec_driver_sql("SELECT public_export_generation FROM problems").scalar_one() == 4
        assert connection.exec_driver_sql("SELECT public_export_generation FROM arena_problems").scalar_one() == 8
    engine.dispose()
