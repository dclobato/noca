#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL proofs for the AI credit balance split out of ``arena_users``.

SQLite serialises its writers, so lost updates, the double-spend of the last credit
and the all-or-nothing balance-plus-history transaction are demonstrated here with
genuinely independent connections. Follows the "try, then skip" contract of the other
``*_postgresql.py`` modules.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import NullPool

import arena.models.arena_ai_credit_transactions  # noqa: F401
import arena.models.arena_users  # noqa: F401
from arena.config import settings
from arena.database import create_engine
from arena.models.arena_ai_credit_transactions import ArenaAiCreditTransaction
from arena.models.arena_user_ai_credits import ArenaUserAiCredits
from arena.models.arena_users import ArenaUser
from arena.services.user_ai_credit_service import consume_ai_credit, top_up_ai_credits
from shared.enumerations import ArenaRole
from shared.services.arena_account_lifecycle import lock_arena_user
from tests.conftest import skip_unless_schema_at_head


@pytest_asyncio.fixture
async def postgres_engine() -> AsyncIterator[AsyncEngine]:
    """Yield an engine bound to a real PostgreSQL database, or skip."""
    engine = create_engine(settings.db_url, poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise their own unwrapped errors
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        await skip_unless_schema_at_head(connection, safe_url)
        await connection.close()
        yield engine
    finally:
        await engine.dispose()


async def _seed(engine: AsyncEngine, credits: int) -> str:
    """Commit one user with a balance row and return its id."""
    user_id = str(uuid.uuid4())
    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        user = ArenaUser(
            id=user_id,
            nome="Credit Concurrency",
            username=f"credit-{user_id[:8]}",
            email_normalizado=f"credit-{user_id}@test.example",
            password_hash="x",
            role=ArenaRole.ARENA_USER,
            ativo=True,
            email_confirmado=True,
            ai_credit_state=ArenaUserAiCredits(ai_backend_credits=credits),
        )
        session.add(user)
        await session.commit()
    return user_id


async def _delete(engine: AsyncEngine, user_id: str) -> None:
    """Remove the seeded user; the balance and its transactions go by cascade."""
    async with AsyncSession(bind=engine) as session:
        await session.execute(delete(ArenaUser).where(ArenaUser.id == user_id))
        await session.commit()


async def _load(session: AsyncSession, user_id: str) -> ArenaUser:
    return (
        await session.execute(
            select(ArenaUser).where(ArenaUser.id == user_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _history(engine: AsyncEngine, user_id: str) -> list[ArenaAiCreditTransaction]:
    async with AsyncSession(bind=engine) as session:
        result = await session.execute(
            select(ArenaAiCreditTransaction).where(ArenaAiCreditTransaction.user_id == user_id)
        )
        return list(result.scalars())


@pytest.mark.asyncio
async def test_concurrent_top_ups_do_not_lose_credits_and_log_consistent_balances(
    postgres_engine: AsyncEngine,
) -> None:
    user_id = await _seed(postgres_engine, credits=0)

    async def top_up() -> None:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            assert await top_up_ai_credits(await _load(session, user_id), 1, session) is True
            await session.commit()

    try:
        await asyncio.gather(*(top_up() for _ in range(20)))
        async with AsyncSession(bind=postgres_engine) as session:
            assert (await _load(session, user_id)).ai_backend_credits == 20
        history = await _history(postgres_engine, user_id)
        # Each statement saw the previous committed balance, so the logged balances are exactly 1..20.
        assert sorted(tx.balance_after for tx in history) == list(range(1, 21))
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_two_racing_consumers_cannot_spend_the_last_credit_twice(postgres_engine: AsyncEngine) -> None:
    user_id = await _seed(postgres_engine, credits=1)

    async def consume() -> bool:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            spent = await consume_ai_credit(await _load(session, user_id), session)
            await session.commit()
            return spent

    try:
        outcomes = await asyncio.gather(consume(), consume())
        assert sorted(outcomes) == [False, True]
        async with AsyncSession(bind=postgres_engine) as session:
            assert (await _load(session, user_id)).ai_backend_credits == 0
        history = await _history(postgres_engine, user_id)
        assert [(tx.amount, tx.balance_after) for tx in history] == [(-1, 0)]
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_a_rollback_restores_the_balance_and_the_history_together(postgres_engine: AsyncEngine) -> None:
    user_id = await _seed(postgres_engine, credits=3)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            user = await _load(session, user_id)
            assert await consume_ai_credit(user, session) is True
            assert await top_up_ai_credits(user, 10, session) is True
            assert user.ai_backend_credits == 12
            await session.rollback()

        async with AsyncSession(bind=postgres_engine) as session:
            assert (await _load(session, user_id)).ai_backend_credits == 3
        assert await _history(postgres_engine, user_id) == []
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_a_consumer_waits_for_an_uncommitted_top_up_then_spends_it(postgres_engine: AsyncEngine) -> None:
    """The account lock queues the consumer behind the top-up; it then sees the committed balance."""
    user_id = await _seed(postgres_engine, credits=0)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as first:
            assert await top_up_ai_credits(await _load(first, user_id), 1, first) is True

            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as second:
                pending = asyncio.create_task(consume_ai_credit(await _load(second, user_id), second))
                await asyncio.sleep(0.75)
                assert not pending.done(), "the consumer did not wait for the top-up's account lock"
                await first.commit()
                assert await asyncio.wait_for(pending, timeout=10) is True
                await second.commit()

        async with AsyncSession(bind=postgres_engine) as session:
            assert (await _load(session, user_id)).ai_backend_credits == 0
        history = await _history(postgres_engine, user_id)
        assert sorted((tx.amount, tx.balance_after) for tx in history) == [(-1, 0), (1, 1)]
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_a_top_up_does_not_deadlock_with_an_account_first_review_request(postgres_engine: AsyncEngine) -> None:
    """An AI review request locks the account and then spends from the balance; a top-up must queue behind it."""
    user_id = await _seed(postgres_engine, credits=2)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as review:
            requester = await _load(review, user_id)
            assert await lock_arena_user(review, user_id) == user_id

            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as admin:
                target = await _load(admin, user_id)
                pending = asyncio.create_task(top_up_ai_credits(target, 5, admin))
                await asyncio.sleep(0.75)
                assert not pending.done(), "the top-up did not wait for the account row lock"

                # Spending now would deadlock if the top-up already held the balance row.
                assert await consume_ai_credit(requester, review) is True
                await review.commit()

                assert await asyncio.wait_for(pending, timeout=10) is True
                await admin.commit()

        async with AsyncSession(bind=postgres_engine) as session:
            assert (await _load(session, user_id)).ai_backend_credits == 6
        history = await _history(postgres_engine, user_id)
        assert sorted((tx.amount, tx.balance_after) for tx in history) == [(-1, 1), (5, 6)]
    finally:
        await _delete(postgres_engine, user_id)
