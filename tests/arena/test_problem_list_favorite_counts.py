#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Cached favorite counts on the public catalogue and the admin problem list.

The lists read ``arena_problem_ratings.favorite_users``, which the rating cycle
rewrites; only the viewer's own favorite marker is live.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_service
from arena.services.problem_browse_service import get_adjacent_problem_numbers, list_enabled_problems_paginated
from shared.db_schema.arena import arena_problem_favorites, arena_problem_ratings
from shared.enumerations import ArenaRole
from shared.services.arena_rating import rate_all_problems
from tests.arena.test_problem_browse_service import _make_problem, _make_user

_ROOT = Path(__file__).resolve().parents[2]
_PUBLIC_TEMPLATE = _ROOT / "arena" / "template" / "problems" / "problem_list.html"
_ADMIN_TEMPLATE = _ROOT / "arena" / "template" / "admin" / "problem_list.html"


async def _favorite(session: AsyncSession, problem: ArenaProblem, *users: ArenaUser) -> None:
    for user in users:
        await session.execute(arena_problem_favorites.insert().values(problem_id=problem.id, user_id=user.id))


async def _cache(session: AsyncSession, problem: ArenaProblem, favorite_users: int) -> None:
    await session.execute(arena_problem_ratings.insert().values(problem_id=problem.id, favorite_users=favorite_users))


async def _three_problems(session: AsyncSession) -> tuple[ArenaUser, list[ArenaProblem]]:
    """Create problems 201 (1 cached favorite), 202 (2 cached) and 203 (no rating row).

    No live favorite rows exist, so any count the lists show must come from the cache.
    """
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    problems = [await _make_problem(session, owner, arena_number=n, title=f"Fav {n}") for n in (201, 202, 203)]
    await _cache(session, problems[0], 1)
    await _cache(session, problems[1], 2)
    await session.flush()
    return owner, problems


@pytest.mark.asyncio
async def test_public_list_reports_favorite_counts(session: AsyncSession) -> None:
    """Every row carries the cached count; a missing rating row reads as zero."""
    await _three_problems(session)

    pagination = await list_enabled_problems_paginated(session, page=1, sort_by="number_asc")

    assert [(item.arena_number, item.favorites) for item in pagination.items] == [(201, 1), (202, 2), (203, 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sort_by", "expected"),
    [("favorites_desc", [202, 201, 203]), ("favorites_asc", [203, 201, 202])],
)
async def test_public_list_sorts_by_favorites(session: AsyncSession, sort_by: str, expected: list[int]) -> None:
    """Favorite sorting treats a missing rating row as zero and keeps number as tiebreaker."""
    await _three_problems(session)

    pagination = await list_enabled_problems_paginated(session, page=1, sort_by=sort_by)

    assert [item.arena_number for item in pagination.items] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("sort_by", ["favorites_desc", "favorites_asc"])
async def test_favorite_sort_neighbours_follow_the_list(session: AsyncSession, sort_by: str) -> None:
    """Prev/next navigation walks the same order the favorites-sorted list shows."""
    await _three_problems(session)
    numbers = [
        item.arena_number for item in (await list_enabled_problems_paginated(session, page=1, sort_by=sort_by)).items
    ]

    for index, number in enumerate(numbers):
        neighbours = await get_adjacent_problem_numbers(session, number, sort_by=sort_by)
        assert neighbours == (
            numbers[index - 1] if index else None,
            numbers[index + 1] if index + 1 < len(numbers) else None,
        )


@pytest.mark.asyncio
async def test_admin_list_reports_favorite_counts(session: AsyncSession) -> None:
    """The admin list shows the cached favorite counts without making them sortable."""
    owner, _problems = await _three_problems(session)

    pagination = await admin_problem_service.list_problems_paginated(
        session, page=1, per_page=25, caller_id=owner.id, is_admin=False
    )

    assert [(item.arena_number, item.favorites) for item in pagination.items] == [(201, 1), (202, 2), (203, 0)]
    assert "favorites_desc" not in admin_problem_service.VALID_SORTS


@pytest.mark.asyncio
async def test_lists_show_cached_count_while_the_heart_is_live(session: AsyncSession) -> None:
    """A new favorite lights the viewer's heart at once; the count waits for the cycle."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    viewer = await _make_user(session, role=ArenaRole.ARENA_USER)
    other = await _make_user(session, role=ArenaRole.ARENA_USER)
    problem = await _make_problem(session, owner, arena_number=211, title="Fav 211")
    await _cache(session, problem, 5)  # stale: nobody has favorited it yet
    await _favorite(session, problem, viewer, other)
    await session.flush()

    public = (await list_enabled_problems_paginated(session, page=1, user_id=viewer.id)).items[0]
    admin = (
        await admin_problem_service.list_problems_paginated(
            session, page=1, per_page=25, caller_id=owner.id, is_admin=False
        )
    ).items[0]
    assert (public.favorites, public.is_favorite, admin.favorites) == (5, True, 5)

    await rate_all_problems(session)
    await session.flush()

    public = (await list_enabled_problems_paginated(session, page=1, user_id=viewer.id)).items[0]
    assert (public.favorites, public.is_favorite) == (2, True)


def test_templates_render_the_favorites_column() -> None:
    """The public header sorts by favorites; the admin header is a plain label."""
    public = _PUBLIC_TEMPLATE.read_text(encoding="utf-8")
    admin = _ADMIN_TEMPLATE.read_text(encoding="utf-8")

    assert 'problem_sort_link(request, sort_by, "favorites", "Favorites", initial_direction="desc"' in public
    assert "item.favorites" in public
    assert "row.favorites" in admin
    assert 'problem_sort_link(request, sort_by, "favorites"' not in admin
