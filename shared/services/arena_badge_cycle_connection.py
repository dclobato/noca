#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The pinned connection of a badge cycle that commits its own transactions (#323).

A cycle that commits one page at a time needs one connection for its whole
life: the session-level advisory lock and the pass's temporary tables belong to
that backend, and both outlive every commit. This module owns that connection.

Transactions. The connection, never a session, commits. Each step runs in
``async with connection.begin()`` with a session that joins that transaction in
``rollback_only`` mode: the session's ``commit()`` doesn't reach the connection,
its ``rollback()`` does, and its ``close()`` leaves the transaction alone. The
isolation level is set while no transaction is open.

Release. :func:`pinned_connection` always ends by releasing, in ``finally``.
Until the lock acquisition (the lock query and the commit after it) has finished,
whether this backend holds the lock is unknown, and such a connection is
discarded, never pooled. Otherwise: roll back any open transaction, drop the
pass's temporary tables and commit, unlock if this backend holds the lock --
never a lock another backend holds -- and close the connection back to the pool,
with a timeout per step. If any step fails or times out, the unlock reports the
lock wasn't held, or a cancellation arrives during release, the connection is
invalidated instead: closing the backend drops its lock and its temporary tables,
and the pool never reuses it.

Every release path, the discard of an unknown-state connection included, runs in
one task that the release awaits through a shield until it has settled. A
cancellation during release stops the tidying, never the discard, and propagates
once the task has settled; there is never more than one cleanup operation on the
connection. Release faults are logged, never raised in place of the cycle's own
outcome; the cycle's exception or cancellation propagates unchanged.

On SQLite (the test suite) there is no advisory lock; temporary tables already
live as long as the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from shared.services import arena_badge_pass_state
from shared.services.arena_badge_population import drop_pass_population

__all__ = ["RELEASE_STEP_TIMEOUT", "Isolation", "LockState", "in_step", "pinned_connection"]

_LOGGER = logging.getLogger(__name__)

#: Seconds each release step may take before the connection is invalidated.
RELEASE_STEP_TIMEOUT = 10.0

_LOCK = text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")


class Isolation(StrEnum):
    """The isolation level of one step of a cycle."""

    READ_COMMITTED = "READ COMMITTED"
    REPEATABLE_READ = "REPEATABLE READ"


def _is_postgresql(connection: AsyncConnection) -> bool:
    return connection.dialect.name == "postgresql"


async def in_step[T](
    connection: AsyncConnection, isolation: Isolation, work: Callable[[AsyncSession], Awaitable[T]]
) -> T:
    """Run ``work`` in one transaction of ``connection`` and commit it.

    Args:
        connection: The cycle's pinned connection, with no transaction open.
        isolation: The step's isolation level (PostgreSQL only).
        work: Receives a session joined to the transaction; it must not commit.

    Returns:
        Whatever ``work`` returns, once the transaction has committed.
    """
    if _is_postgresql(connection):
        await connection.execution_options(isolation_level=isolation.value)
    async with connection.begin():
        session = AsyncSession(bind=connection, join_transaction_mode="rollback_only", expire_on_commit=False)
        try:
            return await work(session)
        finally:
            await session.close()


class LockState(StrEnum):
    """What this connection's backend is known to hold of the cycle lock."""

    UNKNOWN = "unknown"  # acquisition didn't finish: the backend may hold it
    HELD = "held"
    NOT_HELD = "not-held"  # another backend holds it; never unlock it from here


async def _try_lock(connection: AsyncConnection) -> LockState:
    """Take the cycle lock at session level, then end the transaction that took it.

    Any failure or cancellation before this returns leaves the outcome unknown --
    the server may have granted the lock even if the commit after it failed --
    so the caller must discard the connection rather than pool it.
    """
    if not _is_postgresql(connection):
        return LockState.HELD
    acquired = bool((await connection.execute(_LOCK, {"key": arena_badge_pass_state.CYCLE_LOCK_KEY})).scalar())
    await connection.commit()
    return LockState.HELD if acquired else LockState.NOT_HELD


async def _tidy_and_return(connection: AsyncConnection, lock: LockState) -> bool:
    """Roll back, drop the pass tables, unlock, and close back to the pool.

    Returns:
        Whether the connection went back to the pool clean; ``False`` when the
        unlock found no lock to release, so the caller discards it.
    """
    async with asyncio.timeout(RELEASE_STEP_TIMEOUT):
        if connection.in_transaction():
            await connection.rollback()
    async with asyncio.timeout(RELEASE_STEP_TIMEOUT):
        await in_step(connection, Isolation.READ_COMMITTED, drop_pass_population)
    if lock is LockState.HELD and _is_postgresql(connection):
        async with asyncio.timeout(RELEASE_STEP_TIMEOUT):
            key = arena_badge_pass_state.CYCLE_LOCK_KEY
            released = bool((await connection.execute(_UNLOCK, {"key": key})).scalar())
            await connection.commit()
        if not released:
            _LOGGER.error("Badge cycle lock was not held at release; discarding the connection")
            return False
    async with asyncio.timeout(RELEASE_STEP_TIMEOUT):
        await connection.close()
    return True


async def _discard(connection: AsyncConnection) -> None:
    """Close the backend so its lock and temporary tables go with it; never pool it again.

    Never raises: a release fault is logged, and must not replace the cycle's own
    outcome.
    """
    try:
        async with asyncio.timeout(RELEASE_STEP_TIMEOUT):
            await connection.invalidate()
    except Exception:
        _LOGGER.exception("Badge cycle connection could not be invalidated")
    with contextlib.suppress(Exception):
        async with asyncio.timeout(RELEASE_STEP_TIMEOUT):
            await connection.close()


async def _release_work(connection: AsyncConnection, lock: LockState, abort: asyncio.Event) -> None:
    """Tidy and return the connection, or discard it; never raises, never runs two steps at once.

    Tidying stops early when ``abort`` is set, and the connection is then discarded.
    The discard itself is never interrupted: its steps are bounded by timeouts, and
    it is the only thing that frees a lock the backend may hold.
    """
    if lock is LockState.UNKNOWN:
        _LOGGER.error("Badge cycle lock acquisition didn't finish; discarding the connection")
    else:
        tidy = asyncio.create_task(_tidy_and_return(connection, lock))
        stop = asyncio.create_task(abort.wait())
        await asyncio.wait({tidy, stop}, return_when=asyncio.FIRST_COMPLETED)
        stop.cancel()
        tidy.cancel()  # no effect once it has finished
        try:
            if await tidy:
                return
        except asyncio.CancelledError:
            _LOGGER.error("Badge cycle cleanup was cancelled; discarding the connection")
        except Exception:
            _LOGGER.exception("Badge cycle cleanup failed; discarding the connection")
    await _discard(connection)


async def _release(connection: AsyncConnection, lock: LockState) -> None:
    """Return the connection to the pool clean, or discard it, whatever cancellations arrive.

    Every path -- tidying, the final return, and the discard of a connection whose
    lock state is unknown -- runs in one task this coroutine owns and awaits
    through a shield until it has settled. A cancellation during release stops the
    tidying (the connection is then discarded), never the discard, and propagates
    once the task has settled. Release faults are logged, never raised.
    """
    abort = asyncio.Event()
    work = asyncio.create_task(_release_work(connection, lock, abort))
    cancelled: asyncio.CancelledError | None = None
    while True:
        try:
            await asyncio.shield(work)
            break
        except asyncio.CancelledError as error:
            cancelled = cancelled or error
            abort.set()
            if work.done():
                break
    if cancelled is not None:
        raise cancelled


@contextlib.asynccontextmanager
async def pinned_connection(engine: AsyncEngine) -> AsyncIterator[AsyncConnection | None]:
    """Yield a connection holding the cycle lock, or ``None`` when another cycle holds it.

    The connection is always released on the way out (see the module docstring),
    whether the body returns, raises or is cancelled. Until the acquisition
    finishes, its outcome is unknown, and a connection in that state is discarded.
    """
    connection = await engine.connect()
    lock = LockState.UNKNOWN
    try:
        lock = await _try_lock(connection)
        yield connection if lock is LockState.HELD else None
    finally:
        await _release(connection, lock)
