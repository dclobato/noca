#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Whole-database operations of the benchmark, each behind :class:`BenchGate`.

Every function validates *all* the databases it names -- a clone checks both its
source and its destination -- before issuing its first writing statement.
Database names are interpolated as identifiers only after they matched the
``noca_bench_*`` pattern, which admits nothing but ``[a-z0-9_]``.
"""

from __future__ import annotations

from typing import Any

import asyncpg

from .safety import MARKER, AdminTarget, BenchGate, BenchSafetyError, check_name


async def connect(admin: AdminTarget, database: str | None = None) -> Any:
    """Open an asyncpg connection; the password comes from libpq's mechanisms.

    Args:
        admin: Admin target (no credential).
        database: Database to open, defaulting to the maintenance database.

    Returns:
        An asyncpg connection.
    """
    return await asyncpg.connect(
        user=admin.user, host=admin.host, port=admin.port, database=database or admin.maintenance_db
    )


async def _mark(conn: Any, name: str) -> None:
    """Attach the benchmark marker; ``CREATE DATABASE ... TEMPLATE`` does not copy comments."""
    await conn.execute(f"COMMENT ON DATABASE \"{name}\" IS '{MARKER}'")


async def create_database(conn: Any, gate: BenchGate, name: str) -> None:
    """Create an empty, marked benchmark database."""
    await gate.check(conn, name, exists=False)
    await conn.execute(f'CREATE DATABASE "{name}"')
    await _mark(conn, name)


async def clone_database(conn: Any, gate: BenchGate, source: str, destination: str) -> None:
    """Copy ``source`` into a new, marked ``destination`` with ``CREATE DATABASE ... TEMPLATE``.

    Both ends are validated first: a valid destination never authorizes copying an
    unmarked or application database.
    """
    await gate.check(conn, source, exists=True)
    await gate.check(conn, destination, exists=False)
    await conn.execute(f'CREATE DATABASE "{destination}" TEMPLATE "{source}"')
    await _mark(conn, destination)


async def drop_database(conn: Any, gate: BenchGate, name: str) -> None:
    """Drop a marked benchmark database, terminating its leftover sessions.

    A plain ``DROP DATABASE`` runs first: PostgreSQL itself stops autovacuum
    workers on the database and waits for them. ``WITH (FORCE)`` is kept for
    leftover client sessions only, because on PostgreSQL 18 it must also signal
    any autovacuum worker, which a role without ``pg_signal_autovacuum_worker``
    may not do -- a freshly loaded clone often has one running.
    """
    await gate.check(conn, name, exists=True)
    try:
        await conn.execute(f'DROP DATABASE "{name}"')
    except asyncpg.exceptions.ObjectInUseError:
        await conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


async def list_databases(conn: Any, gate: BenchGate) -> tuple[list[str], list[str]]:
    """Return ``(marked, refused)`` among the databases named like benchmark ones.

    ``refused`` lists ``noca_bench_*`` lookalikes without the marker: they are
    reported and never dropped.
    """
    rows = await conn.fetch(
        "SELECT datname, shobj_description(oid, 'pg_database') AS marker FROM pg_database "
        "WHERE datname LIKE 'noca\\_bench\\_%' ORDER BY datname"
    )
    marked: list[str] = []
    refused: list[str] = []
    for row in rows:
        try:
            check_name(row["datname"], gate.admin, gate.dev_name)
        except BenchSafetyError:
            refused.append(row["datname"])
            continue
        (marked if row["marker"] == MARKER else refused).append(row["datname"])
    return marked, refused
