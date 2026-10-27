#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The rating cycle rewrites the cached favorite count from the favorites table."""

from __future__ import annotations

import pytest
from _helpers import _make_problem, _make_user, _seed_rating_row
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from shared.db_schema.arena import arena_problem_favorites, arena_problem_ratings
from shared.services.arena_rating import rate_all_problems


async def _cached_favorites(session: AsyncSession, problem_id: str) -> int:
    return (
        await session.execute(
            select(arena_problem_ratings.c.favorite_users).where(arena_problem_ratings.c.problem_id == problem_id)
        )
    ).scalar_one()


async def _favorite(session: AsyncSession, problem_id: str, *users: ArenaUser) -> None:
    for user in users:
        await session.execute(arena_problem_favorites.insert().values(problem_id=problem_id, user_id=user.id))


@pytest.mark.asyncio
async def test_rate_all_problems_counts_favorites_including_the_owner(session: AsyncSession) -> None:
    """Favorites are not difficulty evidence, so the owner's own favorite counts."""
    owner = await _make_user(session)
    fan = await _make_user(session)
    problem = await _make_problem(session, owner)
    untouched = await _make_problem(session, owner)
    await _favorite(session, problem.id, owner, fan)

    await rate_all_problems(session)

    assert await _cached_favorites(session, problem.id) == 2
    assert await _cached_favorites(session, untouched.id) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("live_favorites", "expected"), [(1, 1), (0, 0)])
async def test_rate_all_problems_corrects_a_stale_favorite_count(
    session: AsyncSession, live_favorites: int, expected: int
) -> None:
    """The cycle replaces a drifted cached value, including after every favorite is removed."""
    owner = await _make_user(session)
    problem = await _make_problem(session, owner)
    await _seed_rating_row(session, problem.id, attempted=0, solved=0, total_tries=0)
    await session.execute(
        update(arena_problem_ratings).where(arena_problem_ratings.c.problem_id == problem.id).values(favorite_users=9)
    )
    if live_favorites:
        await _favorite(session, problem.id, await _make_user(session))

    await rate_all_problems(session)

    assert await _cached_favorites(session, problem.id) == expected
