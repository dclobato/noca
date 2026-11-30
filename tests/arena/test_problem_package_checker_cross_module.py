#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker packages (format version 6) across both domains (issue #383).

Each importer must stage the checker as a ``PENDING`` candidate carrying its
rules, and each exporter must ship source and language from one revision.
A problem crossing the Contest/Arena boundary keeps its strategy, its checker,
each case's reference output, present or not.

They live under ``tests/arena`` because the Arena suite is the one that already
reaches into ``web`` (see ``tests/arena/_admin_problem_app.py``).
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings as arena_settings
from arena.models.arena_problems import ArenaProblemCustomValidator
from arena.services import admin_problem_service
from shared.enumerations import CustomValidatorCandidateState, ProblemValidatorType
from shared.services.custom_validator import promote_candidate, reject_candidate, stage_candidate
from shared.services.imageprocessing_service import ImageProcessingService
from shared.services.problem_package import read_problem_package
from tests.arena.test_admin_problem_io import _export_zip, _import_zip, _make_author
from tests.shared._checker_package import CHECKER_SOURCE, checker_package_bytes
from tests.web.test_problem_import_service import (
    _make_contest,
    _make_language,
    export_bytes,
    import_problem_from_zip,
)
from web.config import settings as web_settings
from web.models.problem import ProblemCustomValidator
from web.services.problem_service import get_language_limits_map, get_problem_in_contest

_SOURCE = CHECKER_SOURCE


def _checker_package() -> bytes:
    return checker_package_bytes()


def _describe(package_bytes: bytes) -> tuple[Any, ...]:
    """Return what a checker package must preserve: strategy, checker and references."""
    path = Path(tempfile.mkdtemp(prefix="noca-test-checker-")) / "package.zip"
    path.write_bytes(package_bytes)
    with read_problem_package(path) as staged:
        package = staged.package
        outputs = tuple(
            None if case.reference_path is None else case.reference_path.read_bytes() for case in package.test_cases
        )
        return (
            package.metadata.validator_type,
            package.metadata.format_version,
            package.validator,
            outputs,
        )


async def _import_web(session: AsyncSession, contest, package_bytes: bytes):
    return await import_problem_from_zip(
        session,
        contest,
        package_bytes,
        web_settings.PROBLEM_TESTCASE_DIR,
        web_settings.PROBLEM_STATEMENT_DIR,
        ImageProcessingService(),
    )


async def _import_arena(session: AsyncSession, author, package_bytes: bytes):
    return await _import_zip(
        session,
        zip_bytes=package_bytes,
        caller_id=author.id,
        image_service=ImageProcessingService(),
        testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
    )


async def _export_web(session: AsyncSession, contest, problem_id: str) -> bytes:
    problem = await get_problem_in_contest(session, contest, problem_id)
    assert problem is not None
    return export_bytes(problem, await get_language_limits_map(session, problem))


async def _export_arena(session: AsyncSession, author, problem_id: str) -> bytes:
    problem = await admin_problem_service.get_problem(session, problem_id, caller_id=author.id, is_admin=True)
    assert problem is not None
    return _export_zip(problem, author.nome, arena_settings.PROBLEM_TESTCASE_DIR)


async def _setup(session: AsyncSession, uberadmin):
    await _make_language(session, "python3", "Python 3")
    author = await _make_author(session)
    contest = await _make_contest(session, created_by_uberadmin_id=uberadmin.id)
    await session.commit()
    return author, contest


def _assert_pending_checker(row: Any) -> None:
    assert row is not None
    assert row.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert row.candidate_state is CustomValidatorCandidateState.PENDING
    assert row.candidate_token is not None
    assert (row.candidate_language_id, row.candidate_source) == ("python3", _SOURCE)
    assert row.active_source is None


# ── Each importer stages a PENDING checker candidate ──────────────────────────


@pytest.mark.asyncio
async def test_the_contest_importer_creates_a_checker_problem_with_a_pending_candidate(
    session: AsyncSession, uberadmin
) -> None:
    _author, contest = await _setup(session, uberadmin)

    result = await _import_web(session, contest, _checker_package())

    assert result.problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    row = await session.scalar(
        select(ProblemCustomValidator).where(ProblemCustomValidator.problem_id == result.problem.id)
    )
    _assert_pending_checker(row)
    assert row is not None and result.validator_candidate_token == row.candidate_token
    sizes = [case.reference_size_bytes for case in sorted(result.problem.test_cases, key=lambda case: case.ordinal)]
    assert sizes == [2, None, 0]


@pytest.mark.asyncio
async def test_the_arena_importer_creates_a_checker_problem_with_a_pending_candidate(
    session: AsyncSession, uberadmin
) -> None:
    author, _contest = await _setup(session, uberadmin)

    result = await _import_arena(session, author, _checker_package())

    assert result.problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    row = await session.scalar(
        select(ArenaProblemCustomValidator).where(ArenaProblemCustomValidator.problem_id == result.problem.id)
    )
    _assert_pending_checker(row)
    problem = await admin_problem_service.get_problem(session, result.problem.id, caller_id=author.id, is_admin=True)
    assert problem is not None
    assert [case.reference_size_bytes for case in sorted(problem.test_cases, key=lambda c: c.ordinal)] == [2, None, 0]


# ── Round trips across the boundary ───────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["web", "arena"])
async def test_a_checker_problem_round_trips_between_domains(session: AsyncSession, uberadmin, origin: str) -> None:
    author, contest = await _setup(session, uberadmin)
    expected = (
        ProblemValidatorType.OUTPUT_CHECKER,
        6,
        _describe(_checker_package())[2],
        (b"7\n", None, b""),
    )
    package_bytes = _checker_package()
    for domain in [origin, "arena" if origin == "web" else "web", origin]:
        if domain == "web":
            result = await _import_web(session, contest, package_bytes)
            package_bytes = await _export_web(session, contest, result.problem.id)
        else:
            result = await _import_arena(session, author, package_bytes)
            package_bytes = await _export_arena(session, author, result.problem.id)
        assert result.problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
        assert _describe(package_bytes) == expected


# ── An export ships one revision's source and language ─────────────────

_OTHER_SOURCE = "import sys\nsys.exit(1)\n"
# A different language, so a mix of the two revisions is visible in every field.
_OTHER_LANGUAGE = "cpp20"


async def _checker_row(session: AsyncSession, domain: str, author, contest):
    if domain == "web":
        result = await _import_web(session, contest, _checker_package())
        model: Any = ProblemCustomValidator
    else:
        result = await _import_arena(session, author, _checker_package())
        model = ArenaProblemCustomValidator
    row = await session.scalar(select(model).where(model.problem_id == result.problem.id))
    assert row is not None
    return result.problem.id, row


async def _export(session: AsyncSession, domain: str, author, contest, problem_id: str) -> bytes:
    if domain == "web":
        return await _export_web(session, contest, problem_id)
    return await _export_arena(session, author, problem_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["web", "arena"])
@pytest.mark.parametrize("candidate_state", ["pending", "invalid"])
async def test_an_export_ships_the_active_revision_over_a_different_candidate(
    session: AsyncSession, uberadmin, domain: str, candidate_state: str
) -> None:
    author, contest = await _setup(session, uberadmin)
    problem_id, row = await _checker_row(session, domain, author, contest)
    assert promote_candidate(row, token=row.candidate_token)
    token = stage_candidate(row, language_id=_OTHER_LANGUAGE, source=_OTHER_SOURCE)
    if candidate_state == "invalid":
        assert reject_candidate(row, token=token, compile_log="syntax error")
    await session.commit()

    _strategy, _version, validator, _outputs = _describe(await _export(session, domain, author, contest, problem_id))

    assert validator is not None and (validator.language_id, validator.source) == ("python3", _SOURCE)


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["web", "arena"])
async def test_an_export_without_an_active_revision_ships_the_candidate(
    session: AsyncSession, uberadmin, domain: str
) -> None:
    author, contest = await _setup(session, uberadmin)
    problem_id, row = await _checker_row(session, domain, author, contest)
    stage_candidate(row, language_id=_OTHER_LANGUAGE, source=_OTHER_SOURCE)
    await session.commit()

    _strategy, _version, validator, _outputs = _describe(await _export(session, domain, author, contest, problem_id))

    assert validator is not None and (validator.language_id, validator.source) == (_OTHER_LANGUAGE, _OTHER_SOURCE)
