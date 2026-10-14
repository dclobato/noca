#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena user AI backend credit operations.

Handles atomic credit top-up and consumption with full transaction logging.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import insert, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from arena.models.arena_users import ArenaUser
from shared.db_schema.arena import arena_user_ai_credits as _credits_table
from shared.db_schema.arena.arena_ai_credit_transactions import arena_ai_credit_transactions as _credit_tx_table
from shared.services.arena_account_lifecycle import lock_arena_user

logger = logging.getLogger(__name__)


async def _sync_loaded_balance(session: AsyncSession, usuario: ArenaUser, balance: int) -> None:
    """Reflect a balance written in SQL on the ORM object without marking it dirty.

    When the object was loaded without a balance row (the row was just created by
    an upsert), the relationship is reloaded instead.
    """
    state = usuario.ai_credit_state
    if state is not None:
        set_committed_value(state, "ai_backend_credits", balance)
    else:
        await session.refresh(usuario, attribute_names=["ai_credit_state"])


async def top_up_ai_credits(
    usuario: ArenaUser,
    quantity: int,
    session: AsyncSession,
    *,
    admin_id: str | None = None,
    request_id: str | None = None,
) -> bool:
    """Add AI backend credits to a user's balance and record the transaction.

    The account row is locked first and the balance is then an atomic additive upsert, so concurrent top-ups never lose
    one another and each ``balance_after`` is the value that statement produced.
    A user without a balance row starts from zero. The balance and the
    transaction row are written in the caller's transaction.

    Args:
        usuario: Arena user to credit.
        quantity: Number of credits to add (must be positive).
        session: Active async database session.
        admin_id: Id of the admin performing the top-up; recorded in the transaction log.
        request_id: AI review request the grant belongs to (an admin requeue's credit);
            recorded in the transaction log.

    Returns:
        bool: ``True`` on success, ``False`` when ``quantity`` is not positive.
    """
    if quantity <= 0:
        return False
    # Lock order is the account row, then its balance: the transaction row's foreign key
    # needs the account row anyway, and an AI review request locks the account first.
    # Taking the balance first would deadlock against it (PostgreSQL 40P01).
    await lock_arena_user(session, usuario.id)
    insert_fn = sqlite_insert if session.bind is not None and session.bind.dialect.name == "sqlite" else pg_insert
    balance = (
        await session.execute(
            insert_fn(_credits_table)
            .values(user_id=usuario.id, ai_backend_credits=quantity)
            .on_conflict_do_update(
                index_elements=["user_id"],
                set_={"ai_backend_credits": _credits_table.c.ai_backend_credits + quantity},
            )
            .returning(_credits_table.c.ai_backend_credits)
        )
    ).scalar_one()
    await _sync_loaded_balance(session, usuario, int(balance))
    await session.execute(
        insert(_credit_tx_table).values(
            id=str(uuid.uuid4()),
            user_id=usuario.id,
            amount=quantity,
            balance_after=balance,
            transaction_type="topup",
            admin_id=admin_id,
            request_id=request_id,
        )
    )
    await session.flush()
    logger.info("Topped up %d AI credits for %s (total=%d)", quantity, usuario.email, balance)
    return True


async def consume_ai_credit(
    usuario: ArenaUser,
    session: AsyncSession,
    *,
    submission_id: str | None = None,
    quantity: int = 1,
    request_id: str | None = None,
) -> bool:
    """Atomically decrement ``quantity`` AI backend credits from the user's balance.

    The account row is locked first, as in ``top_up_ai_credits``. A single
    ``UPDATE ... WHERE ai_backend_credits > 0 RETURNING`` then takes the balance row
    lock and spends the credits, so two requests racing for the last credits cannot
    both succeed and the balance never goes negative. The transaction row is
    written in the same transaction.

    Args:
        usuario: Arena user from whom to deduct a credit.
        session: Active async database session.
        submission_id: Id of the submission triggering the consumption; recorded in the
            transaction log.
        quantity: Credits to spend (positive); the balance must cover all of them.
        request_id: AI review request the consumption pays for; recorded in the log.

    Returns:
        bool: ``True`` when the credits were consumed, ``False`` when the balance is
            below ``quantity`` or the user has no balance row.
    """
    if quantity <= 0:
        return False
    await lock_arena_user(session, usuario.id)
    balance = (
        await session.execute(
            update(_credits_table)
            .where(_credits_table.c.user_id == usuario.id, _credits_table.c.ai_backend_credits >= quantity)
            .values(ai_backend_credits=_credits_table.c.ai_backend_credits - quantity)
            .returning(_credits_table.c.ai_backend_credits)
        )
    ).scalar_one_or_none()
    if balance is None:
        return False
    await _sync_loaded_balance(session, usuario, int(balance))
    await session.execute(
        insert(_credit_tx_table).values(
            id=str(uuid.uuid4()),
            user_id=usuario.id,
            amount=-quantity,
            balance_after=balance,
            transaction_type="consumption",
            submission_id=submission_id,
            request_id=request_id,
        )
    )
    await session.flush()
    logger.info("Consumed %d AI credit(s) for %s (remaining=%d)", quantity, usuario.email, balance)
    return True
