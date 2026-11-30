#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The candidate job promotes an output checker's language and source (#382).

These run the real job against the real validator table, because the property
that matters -- language and source move together and only for the
candidate the job was started for -- is a property of the token-fenced UPDATE.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from autojudge import custom_validator_validation as validation
from autojudge.types import CompileResult
from shared.db_schema import problem_custom_validators
from shared.enumerations import CustomValidatorActiveState, CustomValidatorCandidateState, ProblemValidatorType
from shared.language_registry import default_language_registry
from web.models.contest import Contest
from web.models.problem import Problem

_TOKEN = "candidate-token"


async def _checker_problem(session: AsyncSession, contest: Contest, *, with_active: bool = True) -> str:
    """Create a checker problem with an active checker and a pending replacement."""
    problem = Problem(
        contest_id=contest.id,
        title="Checker",
        ordinal=1,
        color="#123456",
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    session.add(problem)
    await session.flush()
    active: dict[str, Any] = (
        {
            "active_language_id": "python3",
            "active_source": "print('old')",
            "active_state": CustomValidatorActiveState.VALID,
            "active_validated_at": datetime(2026, 11, 1, tzinfo=UTC),
        }
        if with_active
        else {}
    )
    await session.execute(
        problem_custom_validators.insert().values(
            problem_id=problem.id,
            validator_type=ProblemValidatorType.OUTPUT_CHECKER,
            candidate_language_id="gcc-cpp23",
            candidate_source="int main(){}",
            candidate_token=_TOKEN,
            candidate_state=CustomValidatorCandidateState.PENDING,
            **active,
        )
    )
    await session.commit()
    return problem.id


async def _run(engine: AsyncEngine, problem_id: str) -> None:
    async with engine.connect() as connection:
        await validation.process_custom_validator_validation(
            validation_id=_TOKEN,
            domain="contest",
            problem_id=problem_id,
            candidate_token=_TOKEN,
            connection=connection,
            language_registry=default_language_registry(),
            docker_client=Mock(),
            executor=Mock(),
        )


async def _row(engine: AsyncEngine, problem_id: str) -> Any:
    async with engine.connect() as connection:
        return (
            await connection.execute(
                select(problem_custom_validators).where(problem_custom_validators.c.problem_id == problem_id)
            )
        ).one_or_none()


def _compile(result: CompileResult, before: Callable[[], Awaitable[None]] | None = None) -> Any:
    async def fake(*_args: object, **_kwargs: object) -> CompileResult:
        if before is not None:
            await before()
        return result

    return fake


_OK = CompileResult(success=True, exit_code=0, compile_log="", artifact_data=b"binary")
_REJECTED = CompileResult(success=False, exit_code=1, compile_log="error: expected ';'", artifact_data=None)


@pytest.mark.asyncio
async def test_success_before_start_promotes_language_and_source_together(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    running_contest.start_time = datetime.now(UTC) + timedelta(hours=1)
    problem_id = await _checker_problem(session, running_contest)
    monkeypatch.setattr(validation, "compile_submission", _compile(_OK))

    await _run(engine, problem_id)

    row = await _row(engine, problem_id)
    assert (row.active_language_id, row.active_source) == ("gcc-cpp23", "int main(){}")
    assert row.active_state == CustomValidatorActiveState.VALID
    assert row.candidate_token is None


@pytest.mark.asyncio
async def test_success_after_start_keeps_active_checker_until_publication(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compilation after the start preserves the active revision."""
    problem_id = await _checker_problem(session, running_contest)
    monkeypatch.setattr(validation, "compile_submission", _compile(_OK))

    await _run(engine, problem_id)

    row = await _row(engine, problem_id)
    assert (row.active_language_id, row.active_source) == ("python3", "print('old')")
    assert row.candidate_state == CustomValidatorCandidateState.VALIDATED
    assert row.candidate_token == _TOKEN
    assert row.candidate_validated_at is not None and row.candidate_compile_log is None


@pytest.mark.asyncio
async def test_a_compile_error_rejects_only_the_candidate(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id = await _checker_problem(session, running_contest)
    monkeypatch.setattr(validation, "compile_submission", _compile(_REJECTED))

    await _run(engine, problem_id)

    row = await _row(engine, problem_id)
    assert row.candidate_state == CustomValidatorCandidateState.INVALID
    assert "expected ';'" in row.candidate_compile_log
    assert (row.active_language_id, row.active_source) == ("python3", "print('old')")


@pytest.mark.asyncio
async def test_an_infrastructure_failure_leaves_the_candidate_pending_and_the_active_checker(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id = await _checker_problem(session, running_contest)

    async def broken(*_args: object, **_kwargs: object) -> CompileResult:
        raise RuntimeError("Docker unavailable")

    monkeypatch.setattr(validation, "compile_submission", broken)

    with pytest.raises(RuntimeError):
        await _run(engine, problem_id)

    row = await _row(engine, problem_id)
    assert row.candidate_state == CustomValidatorCandidateState.PENDING
    assert row.candidate_token == _TOKEN
    assert row.active_source == "print('old')"


@pytest.mark.asyncio
async def test_a_replacement_staged_during_compilation_survives_the_old_result(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finished compile belongs to a token that is gone: nothing is promoted over the newer candidate."""
    problem_id = await _checker_problem(session, running_contest)

    async def replace_candidate() -> None:
        async with engine.begin() as connection:
            await connection.execute(
                update(problem_custom_validators)
                .where(problem_custom_validators.c.problem_id == problem_id)
                .values(
                    candidate_token="newer-token",
                    candidate_source="print('newer')",
                )
            )

    monkeypatch.setattr(validation, "compile_submission", _compile(_OK, before=replace_candidate))

    await _run(engine, problem_id)

    row = await _row(engine, problem_id)
    assert row.active_source == "print('old')"
    assert row.candidate_token == "newer-token"
    assert row.candidate_state == CustomValidatorCandidateState.PENDING


@pytest.mark.asyncio
async def test_a_removal_during_compilation_is_not_undone(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id = await _checker_problem(session, running_contest)

    async def remove_checker() -> None:
        async with engine.begin() as connection:
            await connection.execute(
                delete(problem_custom_validators).where(problem_custom_validators.c.problem_id == problem_id)
            )

    monkeypatch.setattr(validation, "compile_submission", _compile(_OK, before=remove_checker))

    await _run(engine, problem_id)

    assert await _row(engine, problem_id) is None
