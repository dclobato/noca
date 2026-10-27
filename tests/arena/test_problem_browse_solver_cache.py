#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Cached solver counts remain consistent across list, sort, and personal status."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.problem_browse_service import get_adjacent_problem_numbers, list_enabled_problems_paginated
from shared.db_schema.arena import arena_problem_ratings
from shared.enumerations import ArenaRole
from tests.arena.test_problem_browse_service import _make_problem, _make_user, _record_solver


@pytest.mark.asyncio
async def test_public_problem_list_excludes_owner_from_aggregate_stats(
    session: AsyncSession,
) -> None:
    """Aggregate solver count excludes only the problem owner; all roles count.

    The cached count represents the non-owner solves, while the excluded
    owner's own solved marker still surfaces as a personal label.
    """
    author = await _make_user(session, role=ArenaRole.ARENA_USER)
    judge = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN)
    problem = await _make_problem(session, author)

    # Counted: judge and admin solves. Excluded: the owner's own solve.
    await _record_solver(session, problem=problem, user=judge)
    await _record_solver(session, problem=problem, user=admin)
    await _record_solver(session, problem=problem, user=author)
    await session.execute(
        arena_problem_ratings.insert().values(
            problem_id=problem.id,
            attempted_users=4,
            solved_users=2,
            total_tries_before_solve=2,
            rating=50,
        )
    )
    await session.flush()

    # The author (owner) views the list: their own solve is excluded from the
    # aggregate but the personal solved marker remains.
    pagination = await list_enabled_problems_paginated(
        session,
        page=1,
        user_id=author.id,
    )

    assert pagination.total == 1
    item = pagination.items[0]
    assert item.id == problem.id
    assert item.difficulty.state == "unknown"
    assert item.difficulty.value is None
    assert item.solved == 2  # judge and admin count; only the owner is excluded
    assert item.ac_rate == 0.5
    assert item.is_solved is True


@pytest.mark.parametrize(
    "sort_by, expected",
    [("solvers_asc", [10, 20, 30, 40, 50]), ("solvers_desc", [50, 30, 40, 10, 20])],
)
async def test_cached_solver_order_spans_pages_and_neighbours(
    session: AsyncSession, sort_by: str, expected: list[int], sql_statements: list[str]
) -> None:
    """Missing and zero caches tie; live solves cannot override snapshot order."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    solver = await _make_user(session, role=ArenaRole.ARENA_USER)
    for number, cached in [(10, None), (20, 0), (30, 1), (40, 1), (50, 2)]:
        problem = await _make_problem(session, owner, arena_number=number)
        if cached is not None:
            await session.execute(
                arena_problem_ratings.insert().values(
                    problem_id=problem.id,
                    attempted_users=4,
                    solved_users=cached,
                    total_tries_before_solve=cached,
                    rating=50,
                )
            )
        # Contradict the cache: only missing/zero rows have a live solver.
        if number <= 20:
            await _record_solver(session, problem=problem, user=solver)

    pages = [
        await list_enabled_problems_paginated(session, page=page, per_page=2, sort_by=sort_by) for page in (1, 2, 3)
    ]
    items = [item for page in pages for item in page.items]
    assert [item.arena_number for item in items] == expected
    by_number = {item.arena_number: item for item in items}
    assert [by_number[number].solved for number in (10, 20, 30, 40, 50)] == [None, None, 1, 1, 2]
    assert by_number[10].ac_rate is None
    assert by_number[20].ac_rate == 0.0
    assert by_number[50].ac_rate == 0.5
    assert by_number[50].difficulty.state == "unknown"

    sql_statements.clear()
    for index, number in enumerate(expected):
        assert await get_adjacent_problem_numbers(session, number, sort_by=sort_by) == (
            expected[index - 1] if index else None,
            expected[index + 1] if index + 1 < len(expected) else None,
        )
    assert len(sql_statements) == 5
    for statement in sql_statements:
        assert "arena_problem_solvers" not in statement.lower()
        assert statement.lower().count("join arena_problem_ratings") == 1


@pytest.mark.parametrize("cached, attempts", [(None, 0), (0, 0), (0, 2), (1, 2)])
async def test_personal_solved_changes_without_refreshing_cache(
    session: AsyncSession, cached: int | None, attempts: int
) -> None:
    """A new live solve changes personal status while count and AC rate stay cached."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    viewer = await _make_user(session, role=ArenaRole.ARENA_USER)
    problem = await _make_problem(session, owner)
    if cached is not None:
        await session.execute(
            arena_problem_ratings.insert().values(
                problem_id=problem.id,
                attempted_users=attempts,
                solved_users=cached,
                total_tries_before_solve=cached,
                rating=50,
            )
        )
    before = (await list_enabled_problems_paginated(session, page=1, user_id=viewer.id)).items[0]
    assert before.is_solved is False
    await _record_solver(session, problem=problem, user=viewer)
    after = (await list_enabled_problems_paginated(session, page=1, user_id=viewer.id)).items[0]
    assert after.is_solved is True
    assert before.solved == after.solved == (cached or None)
    assert before.ac_rate == after.ac_rate == (None if cached is None else cached / attempts if attempts else 0.0)
