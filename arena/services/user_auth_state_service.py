#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Writes to the per-user authentication state in ``arena_user_auth_state``.

``session_version`` bumps are atomic SQL increments so concurrent invalidations
are never lost. A user without a state row is an error: nothing here creates a
row on demand or assumes ``session_version = 0``, because that could silently
revive a revoked session or hide a forced password change.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from arena.models.arena_user_auth_state import ArenaUserAuthState
from arena.models.arena_user_credentials import MissingAuthStateError
from arena.models.arena_users import ArenaUser
from shared.db_schema.arena import arena_user_auth_state as _auth_state
from shared.services.arena_account_lifecycle import lock_arena_user

#: Modulus applied to ``session_version``; shared by single-user and bulk bumps.
SESSION_VERSION_MODULUS = 65536


def next_session_version_expression() -> object:
    """Return the SQL expression that increments ``session_version`` modulo 65536.

    Returns:
        object: A SQL expression usable in an ``UPDATE ... SET session_version = ...``.
    """
    return func.mod(_auth_state.c.session_version + 1, SESSION_VERSION_MODULUS)


async def _lock_user_first(session: AsyncSession, usuario: ArenaUser) -> None:
    """Take the account row lock before touching the state row.

    Account deletion, the terms reset and every other writer lock ``arena_users`` first and
    ``arena_user_auth_state`` second. Taking them in the opposite order here lets two
    transactions each hold one and wait for the other (PostgreSQL ``40P01``). Re-entrant
    within a transaction that already holds the lock.

    Raises:
        MissingAuthStateError: When the account no longer exists.
    """
    if await lock_arena_user(session, usuario.id) is None:
        raise MissingAuthStateError(usuario.id)


def require_auth_state(usuario: ArenaUser) -> ArenaUserAuthState:
    """Return the user's authentication state or fail closed.

    Args:
        usuario: Arena user whose ``auth_state`` relationship is loaded.

    Returns:
        ArenaUserAuthState: The loaded state row.

    Raises:
        MissingAuthStateError: When the user has no state row.
    """
    state = usuario.auth_state
    if state is None:
        raise MissingAuthStateError(usuario.id)
    return state


async def lock_auth_state(session: AsyncSession, usuario: ArenaUser) -> ArenaUserAuthState:
    """Lock the user's state row (``SELECT ... FOR UPDATE``) and refresh it.

    The lock is held until the caller's transaction ends, so a read-check-write
    sequence on the row, such as OTP replay detection, is serialized.

    The account row is locked first (see ``_lock_user_first``), so the caller may re-read the
    account afterwards and trust that nothing changes it until the transaction ends.

    Args:
        session: Active async database session.
        usuario: Arena user whose state row to lock.

    Returns:
        ArenaUserAuthState: The freshly loaded, locked row.

    Raises:
        MissingAuthStateError: When the user or its state row does not exist.
    """
    await _lock_user_first(session, usuario)
    state = (
        await session.execute(
            select(ArenaUserAuthState)
            .where(ArenaUserAuthState.user_id == usuario.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if state is None:
        raise MissingAuthStateError(usuario.id)
    return state


async def bump_session_version(session: AsyncSession, usuario: ArenaUser) -> int:
    """Atomically increment the user's ``session_version``.

    Args:
        session: Active async database session; the caller owns the commit.
        usuario: Arena user whose sessions are invalidated.

    Returns:
        int: The new ``session_version``.

    Raises:
        MissingAuthStateError: When the user has no state row.
    """
    await _lock_user_first(session, usuario)
    new_version = (
        await session.execute(
            update(_auth_state)
            .where(_auth_state.c.user_id == usuario.id)
            .values(session_version=next_session_version_expression())
            .returning(_auth_state.c.session_version)
        )
    ).scalar_one_or_none()
    if new_version is None:
        raise MissingAuthStateError(usuario.id)
    if usuario.auth_state is not None:
        set_committed_value(usuario.auth_state, "session_version", new_version)
    return int(new_version)


async def set_force_password_change(session: AsyncSession, usuario: ArenaUser, *, required: bool) -> None:
    """Set or clear the forced-password-change flag together with its timestamp.

    Args:
        session: Active async database session; the caller owns the commit.
        usuario: Arena user to update.
        required: ``True`` to require a change on next login, ``False`` to clear it.

    Raises:
        MissingAuthStateError: When the user has no state row.
    """
    await _lock_user_first(session, usuario)
    marked_at = datetime.now(UTC) if required else None
    result = await session.execute(
        update(_auth_state)
        .where(_auth_state.c.user_id == usuario.id)
        .values(precisa_trocar_senha=required, dta_marcacao_troca_senha=marked_at)
        .returning(_auth_state.c.user_id)
    )
    if result.scalar_one_or_none() is None:
        raise MissingAuthStateError(usuario.id)
    if usuario.auth_state is not None:
        set_committed_value(usuario.auth_state, "precisa_trocar_senha", required)
        set_committed_value(usuario.auth_state, "dta_marcacao_troca_senha", marked_at)


async def apply_password_change(session: AsyncSession, usuario: ArenaUser, new_password: str) -> int:
    """Store a new password, clear the forced change and invalidate old sessions atomically.

    The password columns and the authentication state are written in the
    caller's transaction, so a rollback restores both tables together.

    Args:
        session: Active async database session; the caller owns the commit.
        usuario: Arena user changing the password.
        new_password: Plaintext password to hash and store.

    Returns:
        int: The new ``session_version``, already reflected on ``usuario`` so a new
            JWT can be issued from ``get_token_id()``.

    Raises:
        MissingAuthStateError: When the user has no state row; nothing is changed.
    """
    require_auth_state(usuario)
    await _lock_user_first(session, usuario)
    usuario.password = new_password
    new_version = (
        await session.execute(
            update(_auth_state)
            .where(_auth_state.c.user_id == usuario.id)
            .values(
                precisa_trocar_senha=False,
                dta_marcacao_troca_senha=None,
                session_version=next_session_version_expression(),
            )
            .returning(_auth_state.c.session_version)
        )
    ).scalar_one_or_none()
    if new_version is None:
        raise MissingAuthStateError(usuario.id)
    state = require_auth_state(usuario)
    set_committed_value(state, "session_version", new_version)
    set_committed_value(state, "precisa_trocar_senha", False)
    set_committed_value(state, "dta_marcacao_troca_senha", None)
    await session.flush()
    return int(new_version)
