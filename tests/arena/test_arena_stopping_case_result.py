#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Readers show the case an Arena judgment stopped on, whatever it stored (#381).

An output-checker judgment stores every executed case; the detail page and
batch feedback still show only the stopping case, and never diff an output
checker's opaque reference as if it were an expected output.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_stopping_case_result import load_stopping_case_result
from shared.db_schema.arena import arena_problems, arena_submission_test_results, arena_test_cases
from shared.enumerations import ProblemValidatorType, Verdict
from tests.arena._tc_helpers import make_arena_test_case
from tests.arena.test_arena_submission_routes import (
    _build_app,
    _login_user,
    _make_arena_user,
    _make_language,
    _make_problem_with_tc,
    _make_submission_with_judgment,
)

pytestmark = pytest.mark.asyncio


async def _checker_judgment(session: AsyncSession, verdicts: list[str | None], *, checker: bool = True) -> tuple:
    """A problem with one case per verdict, and a judgment storing a row for each."""
    author = await _make_arena_user(session, email_prefix="stop_author")
    problem = await _make_problem_with_tc(session, author, output_content="secret-answer\n")
    for ordinal in range(2, len(verdicts) + 1):
        session.add(make_arena_test_case(problem.id, ordinal, output_content="secret-answer\n"))
    if checker:
        await session.execute(
            update(arena_problems)
            .where(arena_problems.c.id == problem.id)
            .values(validator_type=ProblemValidatorType.OUTPUT_CHECKER.value)
        )
    await session.commit()
    owner = await _make_arena_user(session, email_prefix="stop_owner")
    language = await _make_language(session)
    submission_id, judgment_id = await _make_submission_with_judgment(
        session, owner, problem, language, verdict=Verdict.WA.value
    )
    case_ids = (
        await session.scalars(
            select(arena_test_cases.c.id)
            .where(arena_test_cases.c.problem_id == problem.id)
            .order_by(arena_test_cases.c.ordinal)
        )
    ).all()
    for ordinal, (case_id, verdict) in enumerate(zip(case_ids, verdicts, strict=True), start=1):
        await session.execute(
            insert(arena_submission_test_results).values(
                id=str(uuid.uuid4()),
                judgment_id=judgment_id,
                test_case_id=case_id,
                test_case_ordinal=ordinal,
                verdict=verdict,
                internal_failure=verdict is None,
                stdout_excerpt="wrong-output\n",
            )
        )
    await session.commit()
    return problem, owner, submission_id, judgment_id


async def test_the_stopping_case_is_the_one_row_that_is_not_ac(session: AsyncSession) -> None:
    problem, _owner, _submission, judgment_id = await _checker_judgment(session, ["AC", "AC", "WA"])

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)

    assert result is not None
    assert (result.verdict, result.test_case_ordinal, result.internal_failure) == ("WA", 3, False)
    # The checker's reference is opaque: no expected-output diff, even for WA.
    assert result.output_diff is None


async def test_an_all_ac_checker_judgment_has_no_stopping_case(session: AsyncSession) -> None:
    problem, _owner, _submission, judgment_id = await _checker_judgment(session, ["AC", "AC"])

    assert await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id) is None


async def test_an_internal_failure_is_the_stopping_case_without_a_verdict(session: AsyncSession) -> None:
    problem, _owner, _submission, judgment_id = await _checker_judgment(session, ["AC", None])

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)

    assert result is not None
    assert (result.verdict, result.test_case_ordinal, result.internal_failure) == (None, 2, True)


async def test_a_standard_wa_still_gets_its_expected_output_diff(session: AsyncSession) -> None:
    problem, _owner, _submission, judgment_id = await _checker_judgment(session, ["WA"], checker=False)

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)

    assert result is not None and result.output_diff is not None


async def test_the_detail_page_of_a_checker_wa_shows_no_expected_output(session: AsyncSession) -> None:
    app = _build_app(session)
    _problem, owner, submission_id, _judgment = await _checker_judgment(session, ["AC", "WA"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        _login_user(client, app, owner)
        response = await client.get(f"/submissions/{submission_id}")

    assert response.status_code == 200
    assert "test case #2" in response.text
    assert "Expected output" not in response.text
    assert "secret-answer" not in response.text
