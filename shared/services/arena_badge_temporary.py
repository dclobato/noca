#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Create and drop the full badge pass's temporary tables (#322, #323).

The pass stages its inputs and its population into temporary tables, which are
not schema, so they need no migration or autovacuum tuning. Their lifetime on
PostgreSQL is the caller's choice (:class:`TemporaryLifetime`):

* ``TRANSACTION`` (``ON COMMIT DROP``): a pass that runs in one transaction,
  committed by its caller. The tables go with that transaction.
* ``SESSION`` (``ON COMMIT PRESERVE ROWS``): a pass that commits one page at a
  time on one pinned connection. The tables survive those commits, and the pass
  drops them -- or closes the connection -- when it ends.

On SQLite, a temporary table always lives as long as its connection.
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import Index, Table, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateIndex, CreateTable

__all__ = ["TemporaryLifetime", "create_temporary", "drop_temporary"]


class TemporaryLifetime(StrEnum):
    """How long a pass's temporary table outlives the transaction that creates it."""

    TRANSACTION = "ON COMMIT DROP"
    SESSION = "ON COMMIT PRESERVE ROWS"


async def create_temporary(
    session: AsyncSession,
    table: Table,
    indexes: tuple[Index, ...] = (),
    *,
    lifetime: TemporaryLifetime = TemporaryLifetime.TRANSACTION,
) -> None:
    """Create ``table`` as a temporary table for this pass, with ``indexes``."""
    dialect = session.get_bind().dialect
    ddl = str(CreateTable(table).compile(dialect=dialect)).strip()
    if dialect.name == "postgresql":
        ddl += f" {lifetime.value}"
    await session.execute(text(ddl))
    if dialect.name != "postgresql":
        return  # SQLite runs the suite's small worlds; the indexes matter at scale
    for index in indexes:
        await session.execute(text(str(CreateIndex(index).compile(dialect=dialect))))


async def drop_temporary(session: AsyncSession, table: Table) -> None:
    """Drop ``table`` from the session's temporary schema, if it exists.

    The name is qualified with the temporary schema, so the statement can never
    reach a permanent table of the same name.
    """
    schema = "pg_temp" if session.get_bind().dialect.name == "postgresql" else "temp"
    await session.execute(text(f"DROP TABLE IF EXISTS {schema}.{table.name}"))
