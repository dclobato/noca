#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rating and streak writes must leave the account row in arena_users untouched."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from _helpers import _make_user
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_user_ratings, arena_users
from shared.services.arena_rating import rate_all_users, rate_user

_PINNED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


async def _pin_updated_at(session: AsyncSession, user_id: str) -> None:
    """Set a known updated_at; the explicit value suppresses the onupdate default."""
    await session.execute(update(arena_users).where(arena_users.c.id == user_id).values(updated_at=_PINNED))
    await session.flush()


async def _updated_at(session: AsyncSession, user_id: str) -> datetime:
    value = await session.scalar(select(arena_users.c.updated_at).where(arena_users.c.id == user_id))
    assert value is not None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


@pytest.mark.asyncio
async def test_rating_recomputation_leaves_updated_at_intact(session: AsyncSession) -> None:
    """A recomputation that leaves the stored value unchanged (0 -> 0) never moves updated_at."""
    user = await _make_user(session)
    await _pin_updated_at(session, user.id)

    await rate_all_users(session=session)

    assert await _updated_at(session, user.id) == _PINNED


@pytest.mark.asyncio
async def test_rate_user_recovers_a_missing_rating_row(session: AsyncSession) -> None:
    """The upsert creates the derived row when it is absent."""
    user = await _make_user(session)
    await session.execute(delete(arena_user_ratings).where(arena_user_ratings.c.user_id == user.id))
    await session.flush()

    await rate_user(session=session, user_id=user.id)

    row = (await session.execute(select(arena_user_ratings).where(arena_user_ratings.c.user_id == user.id))).one()
    assert row.user_rating == 0
    assert row.dta_rating_update is not None


@pytest.mark.asyncio
async def test_rate_user_does_not_overwrite_streaks(session: AsyncSession) -> None:
    """Rating recomputation only writes its own columns."""
    user = await _make_user(session)
    await session.execute(
        update(arena_user_ratings)
        .where(arena_user_ratings.c.user_id == user.id)
        .values(current_streak=4, longest_streak=9)
    )
    await session.flush()

    await rate_user(session=session, user_id=user.id)

    row = (await session.execute(select(arena_user_ratings).where(arena_user_ratings.c.user_id == user.id))).one()
    assert (row.current_streak, row.longest_streak) == (4, 9)


@pytest.mark.asyncio
async def test_account_change_still_updates_updated_at(session: AsyncSession) -> None:
    """Editing a field that stays in arena_users keeps moving its timestamp."""
    user = await _make_user(session)
    await _pin_updated_at(session, user.id)

    await session.execute(update(arena_users).where(arena_users.c.id == user.id).values(nome="Renamed"))
    await session.flush()

    assert await _updated_at(session, user.id) > _PINNED


@pytest.mark.asyncio
async def test_deleting_the_user_cascades_to_the_rating_row(session: AsyncSession) -> None:
    """ORM deletion removes the derived row with the account."""
    user = await _make_user(session)
    user_id = user.id
    assert await session.get(type(user), user_id) is user

    await session.delete(user)
    await session.flush()

    remaining = await session.scalar(
        select(arena_user_ratings.c.user_id).where(arena_user_ratings.c.user_id == user_id)
    )
    assert remaining is None
