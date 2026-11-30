#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Compile and promote staged custom-validator and output-checker revisions.

A token fences promotion, and rejection leaves the active revision intact.
The job compiles only; it never runs the validator or reads a test case.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import docker
from sqlalchemy import select, update

from autojudge.compiler import compile_submission
from autojudge.languages import LanguageConfig
from autojudge.operational import JudgeConfigurationError, OperationalFailureReason
from autojudge.types import SubmissionSource
from shared.db_datetime import as_utc
from shared.db_schema import arena_problem_custom_validators, contests, languages, problem_custom_validators, problems
from shared.enumerations import CustomValidatorActiveState, CustomValidatorCandidateState

_LOG_LIMIT = 16_384


async def process_custom_validator_validation(
    *,
    validation_id: str,
    domain: str,
    problem_id: str,
    candidate_token: str,
    connection: Any,
    language_registry: dict[str, LanguageConfig],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
) -> None:
    """Compile a matching candidate and atomically promote or reject it."""
    table = arena_problem_custom_validators if domain == "arena" else problem_custom_validators
    row = (
        (
            await connection.execute(
                select(table).where(
                    table.c.problem_id == problem_id,
                    table.c.candidate_token == candidate_token,
                    table.c.candidate_state == CustomValidatorCandidateState.PENDING,
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return
    language = language_registry.get(row["candidate_language_id"])
    if language is None:
        if await _language_is_active(connection, row["candidate_language_id"]):
            # The registry is a snapshot taken at worker startup: an active
            # language missing from it is this worker's gap, not the source's.
            await connection.rollback()
            raise JudgeConfigurationError(
                OperationalFailureReason.MISSING_LANGUAGE,
                f"Validator language '{row['candidate_language_id']}' is active but missing from this worker",
            )
        await _reject(connection, table, problem_id, candidate_token, "Unknown or inactive validator language.")
        return
    result = await compile_submission(
        SubmissionSource(validation_id, validation_id, row["candidate_source"]),
        language,
        docker_client,
        executor,
    )
    now = datetime.now(UTC)
    if not result.success or result.artifact_data is None:
        await _reject(connection, table, problem_id, candidate_token, result.compile_log)
        return
    candidate = update(table).where(
        table.c.problem_id == problem_id,
        table.c.candidate_token == candidate_token,
        table.c.candidate_state == CustomValidatorCandidateState.PENDING,
    )
    if domain == "contest":
        contest_id = select(problems.c.contest_id).where(problems.c.id == problem_id).scalar_subquery()
        start_time = await connection.scalar(
            select(contests.c.start_time).where(contests.c.id == contest_id).with_for_update(read=True)
        )
        if (
            start_time is None
            or await connection.scalar(select(problems.c.id).where(problems.c.id == problem_id).with_for_update())
            is None
        ):
            await connection.rollback()
            return
        now = datetime.now(UTC)
        if as_utc(start_time) <= now:
            await connection.execute(
                candidate.values(
                    candidate_state=CustomValidatorCandidateState.VALIDATED,
                    candidate_validated_at=now,
                    updated_at=now,
                )
            )
            await connection.commit()
            return
    await connection.execute(
        candidate.values(
            active_language_id=row["candidate_language_id"],
            active_source=row["candidate_source"],
            active_state=CustomValidatorActiveState.VALID,
            active_validated_at=now,
            candidate_language_id=None,
            candidate_source=None,
            candidate_token=None,
            candidate_state=None,
            candidate_compile_log=None,
            candidate_validated_at=None,
            updated_at=now,
        )
    )
    await connection.commit()


async def _language_is_active(connection: Any, language_id: str) -> bool:
    """Report whether the language registry of record lists ``language_id`` as active."""
    active = await connection.scalar(select(languages.c.active).where(languages.c.id == language_id))
    return bool(active)


async def _reject(connection: Any, table: Any, problem_id: str, token: str, log: str) -> None:
    """Store bounded diagnostics only when the candidate token still matches."""
    now = datetime.now(UTC)
    await connection.execute(
        update(table)
        .where(
            table.c.problem_id == problem_id,
            table.c.candidate_token == token,
            table.c.candidate_state == CustomValidatorCandidateState.PENDING,
        )
        .values(
            candidate_state=CustomValidatorCandidateState.INVALID,
            candidate_compile_log=log[:_LOG_LIMIT],
            candidate_validated_at=now,
            updated_at=now,
        )
    )
    await connection.commit()
