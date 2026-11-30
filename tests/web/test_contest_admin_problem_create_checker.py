#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Creating an output-checker problem from the Contest chooser (#16).

The chooser offers ``checker`` like any other strategy. A checker problem cannot
accept submissions until a checker is active, so creation lands on the validator
page -- which, for a checker problem, is the checker page -- rather than on the
test cases a standard problem starts with.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.enumerations import ProblemValidatorType
from tests.web.test_contest_admin_problem_chooser import (  # reuse the editor harness
    _build_app,
    _create_form,
    upcoming_contest,  # noqa: F401
)
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.users import UberAdmin
from web.routes.contest_admin_problem_checker import router as checker_router

SLUG = "chooser-contest"


@pytest_asyncio.fixture
async def client(session: AsyncSession, upcoming_contest: Contest, uberadmin: UberAdmin) -> AsyncClient:  # noqa: F811
    """The chooser's editor harness plus the checker routes its landing page links to."""
    app: FastAPI = _build_app(session, upcoming_contest, uberadmin)
    app.include_router(checker_router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False)


async def _created(session: AsyncSession, title: str) -> Problem:
    """Return the problem a create stored under ``title``, with its validator loaded.

    Args:
        session: The test database session.
        title: The title the create form submitted.

    Returns:
        Problem: The single problem with that title.
    """
    statement = select(Problem).where(Problem.title == title).options(selectinload(Problem.custom_validator))
    return (await session.execute(statement)).scalar_one()


@pytest.mark.asyncio
async def test_a_checker_create_stores_the_strategy_and_no_checker(client: AsyncClient, session: AsyncSession) -> None:
    """The problem is stored as a checker problem, with no checker revision yet."""
    response = await client.post(f"/c/{SLUG}/admin/problems/new/checker", data=_create_form(title="Any Divisor"))

    assert response.status_code == 303
    problem = await _created(session, "Any Divisor")
    assert problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert problem.custom_validator is None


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
    client: AsyncClient, session: AsyncSession, strategy: ProblemValidatorType, page: str
) -> None:
    """Strategies with a validator program land on its page; standard lands on test cases."""
    response = await client.post(
        f"/c/{SLUG}/admin/problems/new/{strategy.value}", data=_create_form(title="Landing Problem")
    )

    assert response.status_code == 303
    problem = await _created(session, "Landing Problem")
    assert response.headers["location"].endswith(f"/problems/{problem.id}/judgment/{page}")


@pytest.mark.asyncio
async def test_a_new_checker_problem_opens_on_its_checker_page(client: AsyncClient, session: AsyncSession) -> None:
    """The landing page renders for a checker problem that has no checker at all."""
    created = await client.post(f"/c/{SLUG}/admin/problems/new/checker", data=_create_form(title="Fresh Checker"))

    page = await client.get(created.headers["location"])

    assert page.status_code == 200
    assert ">Output checker<" in page.text
    assert "Sample interactions" not in page.text
    problem = await _created(session, "Fresh Checker")
    assert f"/c/{SLUG}/admin/problems/{problem.id}/checker" in page.text
