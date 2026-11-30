#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest backups carry an output checker's source, language, and state (#382).

Restore keeps the active revision only (a staged candidate is never restored),
takes the row's strategy copy from the restored problem, and both validation
stages refuse a strategy that does not match the problem before anything is written.
"""

from __future__ import annotations

import json
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import CustomValidatorActiveState, CustomValidatorCandidateState, ProblemValidatorType
from tests.web.test_backup_checker_reference_outputs import (
    LANGUAGE_ID,
    _export,
    _restore,
    _rewrite,
    _seed_checker_contest,
)
from web.models.contest import Contest
from web.models.problem import Problem, ProblemCustomValidator
from web.models.users import UberAdmin
from web.services.contest_backup_service import ContestBackupError

PROBLEMS_MEMBER = "problems.json"


async def _seed_with_checker(session: AsyncSession, uberadmin: UberAdmin) -> Contest:
    """The reference-output contest, plus an active checker and a pending replacement."""
    contest = await _seed_checker_contest(session, uberadmin)
    problem = (await session.execute(select(Problem).where(Problem.contest_id == contest.id))).scalar_one()
    session.add(
        ProblemCustomValidator(
            problem_id=problem.id,
            validator_type=ProblemValidatorType.OUTPUT_CHECKER,
            active_language_id=LANGUAGE_ID,
            active_source="import sys\nsys.exit(0)\n",
            active_state=CustomValidatorActiveState.VALID,
            active_validated_at=datetime(2026, 11, 1, tzinfo=UTC),
            candidate_language_id=LANGUAGE_ID,
            candidate_source="print('pending')\n",
            candidate_token="pending-token",
            candidate_state=CustomValidatorCandidateState.PENDING,
        )
    )
    await session.commit()
    return contest


def _edit_validator(src: Path, dst: Path, change: Callable[[dict[str, Any]], None]) -> Path:
    """Copy an archive, applying ``change`` to its one custom-validator row."""
    with zipfile.ZipFile(src) as archive:
        entries = json.loads(archive.read(PROBLEMS_MEMBER))
    change(entries[0]["custom_validator"])
    return _rewrite(src, dst, replace={PROBLEMS_MEMBER: json.dumps(entries).encode()})


async def _restored_checker(session: AsyncSession, contest: Contest) -> ProblemCustomValidator:
    problem = (await session.execute(select(Problem).where(Problem.contest_id == contest.id))).scalar_one()
    row = await session.scalar(
        select(ProblemCustomValidator)
        .where(ProblemCustomValidator.problem_id == problem.id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def test_a_backup_round_trips_the_active_checker_verbatim(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_with_checker(session, uberadmin)

    restored_contest = await _restore(session, await _export(session, contest, tmp_path), uberadmin)
    restored = await _restored_checker(session, restored_contest)

    assert restored.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert restored.active_language_id == LANGUAGE_ID
    assert restored.active_source == "import sys\nsys.exit(0)\n"
    assert restored.active_state is CustomValidatorActiveState.VALID
    # A staged candidate is never restored.
    assert restored.candidate_token is None


async def test_an_archive_older_than_the_checker_columns_still_restores(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """A version-9 row has no strategy copy or rule columns: the strategy comes from the problem."""
    contest = await _seed_with_checker(session, uberadmin)

    def strip(row: dict[str, Any]) -> None:
        row.pop("validator_type", None)
        for column in ("active_language_id", "active_source", "active_state", "active_validated_at"):
            row[column] = None

    crafted = _edit_validator(await _export(session, contest, tmp_path), tmp_path / "old.zip", strip)

    restored = await _restored_checker(session, await _restore(session, crafted, uberadmin))

    assert restored.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert restored.active_source is None


def _set(**values: object) -> Callable[[dict[str, Any]], None]:
    def change(row: dict[str, Any]) -> None:
        row.update(values)

    return change


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_set(validator_type="interactive"), "names strategy 'interactive'"),
    ],
    ids=["other-strategy"],
)
async def test_a_strategy_that_does_not_match_the_problem_are_refused_before_restore(
    session: AsyncSession,
    uberadmin: UberAdmin,
    tmp_path: Path,
    change: Callable[[dict[str, Any]], None],
    message: str,
) -> None:
    contest = await _seed_with_checker(session, uberadmin)
    crafted = _edit_validator(await _export(session, contest, tmp_path), tmp_path / "crafted.zip", change)
    contests_before = await session.scalar(select(func.count()).select_from(Contest))

    with pytest.raises(ContestBackupError, match=message):
        await _restore(session, crafted, uberadmin)

    assert await session.scalar(select(func.count()).select_from(Contest)) == contests_before
