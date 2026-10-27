#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""List and adjacency share stable SQL ordering across every supported sort."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection, ArenaRatingProblem
from arena.services import problem_browse_service as browse
from shared.enumerations import ArenaRole, ProblemValidatorType
from tests.arena.test_problem_browse_service import _make_problem, _make_user, _record_solver


@pytest.mark.parametrize("sort_by", sorted(browse.VALID_SORTS))
async def test_adjacency_matches_paginated_search_with_ties(session: AsyncSession, sort_by: str) -> None:
    """Number, title, rating, relevance and solver sorts share scope and tie-breaks."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    solver = await _make_user(session, role=ArenaRole.ARENA_USER)
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.flush()
    problems = [
        await _make_problem(
            session, owner, arena_number=number, title=title, validator_type=ProblemValidatorType.INTERACTIVE
        )
        for number, title in [(10, "Graph Z"), (20, "Graph A"), (30, "Graph A"), (40, "Other")]
    ]
    for problem in problems:
        problem.collection_id = collection.id
    session.add_all(
        [
            ArenaRatingProblem(
                problem_id=problem.id,
                rating=50,
                attempted_users=count,
                solved_users=count,
                total_submissions=0,
                total_tries_before_solve=count,
            )
            for problem, count in zip(problems[:2], [2, 0], strict=True)
        ]
    )
    await session.flush()
    await _record_solver(session, problem=problems[1], user=solver)
    args = {
        "search": "Graph",
        "sort_by": sort_by,
        "collection_id": collection.id,
        "validator_type": ProblemValidatorType.INTERACTIVE,
    }
    page = await browse.list_enabled_problems_paginated(session, page=1, per_page=25, **args)
    numbers = [row.arena_number for row in page.items]
    assert sorted(numbers) == [10, 20, 30]
    if sort_by.startswith("solvers_"):
        assert numbers == ([20, 30, 10] if sort_by == "solvers_asc" else [10, 20, 30])
    for index, number in enumerate(numbers):
        assert await browse.get_adjacent_problem_numbers(session, number, **args) == (
            numbers[index - 1] if index else None,
            numbers[index + 1] if index + 1 < len(numbers) else None,
        )
    # The readable problem no longer matches search: retain neighbours around
    # its sort position instead of making both controls disappear.
    outside = await browse.get_adjacent_problem_numbers(session, 40, **args)
    assert any(number in numbers for number in outside if number is not None)
    assert all(number in numbers for number in outside if number is not None)
    if sort_by.startswith("solvers_"):
        assert outside == ((30, 10) if sort_by == "solvers_asc" else (30, None))
