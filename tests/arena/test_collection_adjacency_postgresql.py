#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL proof of shared search/order and judge-type collection adjacency."""

from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection, ArenaRatingProblem
from arena.services import problem_browse_service as browse
from shared.enumerations import ArenaRole, ProblemValidatorType
from tests.arena.test_problem_browse_service import _make_problem, _make_user
from tests.arena.test_problem_search_postgresql import postgres_search_session  # noqa: F401


async def test_postgresql_collection_search_and_sort_adjacency(postgres_search_session: AsyncSession) -> None:  # noqa: F811
    """Compare actual paginated SQL and window neighbours on the deployed dialect."""
    session = postgres_search_session
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    token = uuid4().hex
    collection = ArenaCollection(name="Navigation " + token, slug="nav-" + token)
    session.add(collection)
    await session.flush()
    problems = []
    for title, count in [("Graph Z", 2), ("Graph A", 0), ("Graph A", None)]:
        problem = await _make_problem(session, owner, title=title, validator_type=ProblemValidatorType.INTERACTIVE)
        problem.collection_id = collection.id
        problems.append(problem)
        if count is not None:
            session.add(
                ArenaRatingProblem(
                    problem_id=problem.id,
                    rating=50,
                    attempted_users=count,
                    solved_users=count,
                    total_tries_before_solve=count,
                    total_submissions=0,
                    favorite_users=count,
                )
            )
    outsider = await _make_problem(session, owner, title="Graph other type")
    outsider.collection_id = collection.id
    await session.flush()
    for sort in browse.VALID_SORTS:
        args = {
            "search": "Graph",
            "sort_by": sort,
            "collection_id": collection.id,
            "validator_type": ProblemValidatorType.INTERACTIVE,
        }
        page = await browse.list_enabled_problems_paginated(session, page=1, **args)
        numbers = [problem.arena_number for problem in page.items]
        assert len(numbers) == 3
        # Cached solver and favorite counts share one rating row: a missing row
        # and a cached zero tie at zero and fall back to number order.
        if sort.startswith(("solvers_", "favorites_")):
            zero_numbers = sorted(problem.arena_number for problem in problems[1:])
            positive_number = problems[0].arena_number
            assert numbers == (
                [*zero_numbers, positive_number] if sort.endswith("_asc") else [positive_number, *zero_numbers]
            )
        for index, number in enumerate(numbers):
            neighbours = await browse.get_adjacent_problem_numbers(session, number, **args)
            assert neighbours == (
                numbers[index - 1] if index else None,
                numbers[index + 1] if index + 1 < len(numbers) else None,
            )
