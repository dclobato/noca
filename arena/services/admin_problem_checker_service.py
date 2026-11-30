#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Staging of Arena output-checker candidates.

The work is split like the interactive validator's
(:mod:`arena.services.admin_problem_validator_service`), so a bad upload is
refused before the database is touched: :func:`parse_checker_upload` only reads
and checks the upload, while :func:`stage_checker_candidate_revision` needs a
persisted problem. The caller owns the transaction and enqueues the returned
job only after its commit.

Two things differ from an interactive validator. A replacement is staged over a
live checker -- which keeps judging until the candidate compiles -- instead of
being refused, and nothing about the problem's test cases changes: an output
checker shows ordinary sample cases.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem, ArenaProblemCustomValidator
from arena.routes.admin_problem_common import validator_languages
from shared.enumerations import ProblemValidatorType
from shared.queue_schema import CustomValidatorValidationJob
from shared.services.custom_validator import build_validation_job, parse_validator_source, stage_candidate
from shared.services.problem_editor_save import lock_problem_row


@dataclass(frozen=True)
class CheckerUpload:
    """A checker upload that passed every check short of being persisted.

    Attributes:
        language_id: A globally active language.
        source: The decoded UTF-8 source.
    """

    language_id: str
    source: str


async def parse_checker_upload(
    session: AsyncSession,
    *,
    language_id: str,
    source_file: UploadFile,
) -> CheckerUpload:
    """Read and check a checker upload without touching the database.

    Args:
        session: Open Arena session, used only to list active languages.
        language_id: The submitted language.
        source_file: The uploaded source.

    Returns:
        CheckerUpload: The checked upload.

    Raises:
        ValueError: If the language is not globally active or the source is empty, oversized, or not UTF-8.
    """
    language_id = (language_id or "").strip()
    active_ids = {row.id for row in await validator_languages(session)}
    if language_id not in active_ids:
        raise ValueError("Checker language is not active.")
    if not source_file.filename:
        raise ValueError("Choose a checker source file.")
    return CheckerUpload(language_id, parse_validator_source(await source_file.read()))


async def stage_checker_candidate_revision(
    session: AsyncSession,
    problem: ArenaProblem,
    upload: CheckerUpload,
) -> CustomValidatorValidationJob:
    """Stage ``upload`` as ``problem``'s checker candidate.

    Args:
        session: Open Arena session; the candidate is staged but not committed.
        problem: Persisted output-checker problem.
        upload: Result of :func:`parse_checker_upload`.

    Returns:
        CustomValidatorValidationJob: The job to enqueue after the caller commits.

    Raises:
        ValueError: If the problem is not an output-checker problem.
    """
    if problem.validator_type is not ProblemValidatorType.OUTPUT_CHECKER:
        raise ValueError("Only an output-checker problem can have an output checker.")
    # Lock, then re-read the validator row: the candidate job may have promoted the
    # previous candidate since this request loaded it, and staging onto that stale
    # copy would let the ORM skip fields the promotion already cleared.
    if not await lock_problem_row(session, "arena", problem.id):
        raise ValueError("Problem not found.")
    checker = await session.scalar(
        select(ArenaProblemCustomValidator)
        .where(ArenaProblemCustomValidator.problem_id == problem.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if checker is None:
        checker = ArenaProblemCustomValidator(problem_id=problem.id, validator_type=problem.validator_type)
        session.add(checker)
    token = stage_candidate(checker, language_id=upload.language_id, source=upload.source)
    return build_validation_job(domain="arena", problem_id=problem.id, candidate_token=token)
