#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Creating an output-checker problem from the Arena chooser (#16).

The chooser offers ``checker`` like any other strategy. A checker problem cannot
accept submissions until a checker is active, so creation lands on the validator
page -- the checker page, for a checker problem -- unless the author arrived with a
validated ``next``, which keeps taking precedence exactly as for every strategy.
"""

from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_admin_problem_chooser import _create_form, _editor_client

import arena.models.arena_problems  # noqa: F401
from arena.models.arena_problems import ArenaProblem, ArenaProblemCustomValidator
from shared.enumerations import ProblemValidatorType


async def _created(session: AsyncSession, title: str) -> ArenaProblem:
    """Return the problem a create stored under ``title``.

    Args:
        session: The test database session.
        title: The title the create form submitted.

    Returns:
        ArenaProblem: The single problem with that title.
    """
    return (await session.execute(select(ArenaProblem).where(ArenaProblem.title == title))).scalar_one()


async def _post(client: AsyncClient, strategy: ProblemValidatorType, **fields: str) -> str:
    """Submit the create form for ``strategy`` and return its redirect target.

    Args:
        client: An authenticated editor client; it is closed afterwards.
        strategy: The strategy named in the create route's path.
        **fields: Create-form fields overriding the defaults.

    Returns:
        str: The ``Location`` of the ``303`` the create answers with.
    """
    async with client:
        response = await client.post(f"/admin/problems/new/{strategy.value}", data=_create_form(**fields))
    assert response.status_code == 303
    return response.headers["location"]


@pytest.mark.asyncio
async def test_a_checker_create_stores_the_strategy_and_no_checker(session: AsyncSession) -> None:
    """The problem is stored disabled as a checker problem, with no checker revision yet."""
    client, _ = await _editor_client(session, "create-checker1@test.example")
    await _post(client, ProblemValidatorType.OUTPUT_CHECKER, title="Any Divisor")

    problem = await _created(session, "Any Divisor")
    assert problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert problem.enabled is False
    validator = await session.execute(
        select(ArenaProblemCustomValidator).where(ArenaProblemCustomValidator.problem_id == problem.id)
    )
    assert validator.scalar_one_or_none() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "page"),
    [
        (ProblemValidatorType.STANDARD, "test-cases"),
        (ProblemValidatorType.INTERACTIVE, "validator"),
        (ProblemValidatorType.OUTPUT_CHECKER, "validator"),
    ],
    ids=lambda value: value.value if isinstance(value, ProblemValidatorType) else value,
)
async def test_a_create_lands_where_the_problem_becomes_judgeable(
    session: AsyncSession, strategy: ProblemValidatorType, page: str
) -> None:
    """Strategies with a validator program land on its page, carrying the list state."""
    client, _ = await _editor_client(session, f"create-checker-landing-{strategy.value}@test.example")
    location = await _post(client, strategy, title="Landing Problem", return_page="3", return_search="graph")

    problem = await _created(session, "Landing Problem")
    assert f"/admin/problems/{problem.id}/judgment/{page}?" in location
    assert "page=3" in location
    assert "search=graph" in location


@pytest.mark.asyncio
async def test_a_validated_next_still_wins_for_a_checker_create(session: AsyncSession) -> None:
    """A same-origin ``next`` is honoured before the strategy's landing page."""
    client, _ = await _editor_client(session, "create-checker-next@test.example")
    location = await _post(
        client, ProblemValidatorType.OUTPUT_CHECKER, title="Checker With Next", next_url="/admin/collections"
    )

    assert location == "/admin/collections"


@pytest.mark.asyncio
async def test_an_offsite_next_falls_back_to_the_checker_page(session: AsyncSession) -> None:
    """An absolute ``next`` is refused: the create lands on the checker page, list state intact."""
    client, _ = await _editor_client(session, "create-checker-offsite@test.example")
    location = await _post(
        client,
        ProblemValidatorType.OUTPUT_CHECKER,
        title="Checker Offsite",
        next_url="https://evil.example/x",
        return_page="3",
        return_search="graph",
    )

    problem = await _created(session, "Checker Offsite")
    assert "evil.example" not in location
    destination = urlsplit(location)
    assert destination.path.endswith(f"/admin/problems/{problem.id}/judgment/validator")
    query = parse_qs(destination.query)
    assert query["page"] == ["3"]
    assert query["search"] == ["graph"]


@pytest.mark.asyncio
async def test_a_new_checker_problem_opens_on_its_checker_page(session: AsyncSession) -> None:
    """The landing page renders for a checker problem that has no checker at all."""
    client, _ = await _editor_client(session, "create-checker-page@test.example")
    async with client:
        created = await client.post("/admin/problems/new/checker", data=_create_form(title="Fresh Checker"))
        page = await client.get(created.headers["location"])

    assert page.status_code == 200
    assert ">Output checker<" in page.text
    assert "Sample interactions" not in page.text
    problem = await _created(session, "Fresh Checker")
    assert f"/admin/problems/{problem.id}/checker" in page.text
