#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Transaction locks shared by Arena account deletion and background writers.

Always lock derived-data rebuilds before users, and users before submissions
and judgments. No lock spans a provider call or survives transaction end.
"""

from sqlalchemy import select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from shared.db_schema import arena_submissions, arena_users

Database = AsyncConnection | AsyncSession


async def acquire_arena_transaction_lock(database: Database, key: str) -> None:
    """Serialize a named operation until commit; SQLite tests need no advisory lock."""
    connection = await database.connection() if isinstance(database, AsyncSession) else database
    if connection.dialect.name == "postgresql":
        await database.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def lock_arena_derived_data(database: Database) -> None:
    """Prevent a rebuild from restoring a snapshot of an already deleted user."""
    await acquire_arena_transaction_lock(database, "arena:derived-data")


async def lock_arena_username(database: Database, username: str) -> None:
    """Serialize handle reservation and assignment using the canonical username."""
    await acquire_arena_transaction_lock(database, f"arena:username:{username}")


async def lock_arena_user(database: Database, user_id: str) -> RowMapping | None:
    """Lock and freshly read an account before writing any of its descendants."""
    return (
        (await database.execute(select(arena_users).where(arena_users.c.id == user_id).with_for_update()))
        .mappings()
        .first()
    )


async def lock_arena_submission(database: Database, submission_id: str) -> bool:
    """Lock user then submission, returning false when either has been deleted."""
    user_id = await database.scalar(select(arena_submissions.c.user_id).where(arena_submissions.c.id == submission_id))
    if user_id is None or await lock_arena_user(database, user_id) is None:
        return False
    return (
        await database.scalar(
            select(arena_submissions.c.id).where(arena_submissions.c.id == submission_id).with_for_update()
        )
    ) is not None
