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


async def lock_arena_user(database: Database, user_id: str) -> str | None:
    """Lock an account before writing any of its descendants.

    Reads the primary key and nothing else: the lock exists so a writer can find
    out whether the account still exists, not to tell it anything about the
    account. Selecting the whole row would also load the account's
    ``EncryptedString`` columns, and decrypting those requires a SecretsManager
    that background writers such as autojudge neither hold nor need in order to
    take a row lock. A caller that does need the account's data reads it with
    :func:`read_locked_arena_user` once this lock is held.

    Args:
        database: Connection or session running the caller's transaction.
        user_id: Identifier of the account to lock.

    Returns:
        str | None: The locked account's id, or None when it no longer exists.
    """
    return await database.scalar(select(arena_users.c.id).where(arena_users.c.id == user_id).with_for_update())


async def read_locked_arena_user(database: Database, user_id: str) -> RowMapping | None:
    """Read every column of an account already locked in this transaction.

    Separate from :func:`lock_arena_user` because the full row includes
    ``EncryptedString`` columns: only a caller that initialised a SecretsManager
    may read it. Takes no lock of its own, so the caller must have locked the
    account first.

    Args:
        database: Connection or session running the caller's transaction.
        user_id: Identifier of the account to read.

    Returns:
        RowMapping | None: Every column of the account, or None when the account
        no longer exists.
    """
    return (await database.execute(select(arena_users).where(arena_users.c.id == user_id))).mappings().first()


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
