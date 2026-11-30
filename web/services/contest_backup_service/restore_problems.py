#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Restore problem metadata and filesystem payloads."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import (
    problem_categories_map as problem_categories_map_t,
)
from shared.db_schema import (
    problem_custom_validators as validators_t,
)
from shared.db_schema import (
    problem_language_limits as language_limits_t,
)
from shared.db_schema import (
    problem_sample_interactions as sample_interactions_t,
)
from shared.db_schema import (
    problems as problems_t,
)
from shared.db_schema import (
    test_cases as test_cases_t,
)
from shared.enumerations import CustomValidatorCandidateState, ProblemValidatorType
from shared.profiling_limits import ceil_div
from shared.services.problem_package.testcase_names import testcase_member_names
from shared.services.testcase_files import save_testcase_files, save_testcase_reference
from web.services.category_service import get_or_create_categories
from web.services.problem_service.files import save_md_statement, save_problem_statement

from .models import PER_RUN_TIME_LIMIT_VERSION, RestoreState
from .serialization import build_insert_values
from .validation import ArchiveIndex, read_member_bytes


async def restore_problems(
    session: AsyncSession,
    entries: list[dict[str, Any]],
    contest_id: str,
    zip_path: Path,
    archive_index: ArchiveIndex,
    testcase_dir: Path,
    statement_dir: Path,
    state: RestoreState,
    format_version: int,
) -> None:
    """Restore all problems and their related rows and payload files.

    Args:
        format_version: The archive's declared version. Below 8 its per-language
            time limits are budgets shared across repetitions rather than
            per-repetition limits, and are converted on the way in.
    """
    for entry in entries:
        problem = entry["problem"]
        new_id = str(uuid.uuid4())
        state.problem_map[problem["id"]] = new_id
        state.created_problem_ids.append(new_id)
        # ``validator_type`` needs no override: the only supported archive version
        # states it, and validation refused the archive otherwise.
        overrides: dict[str, object] = {"id": new_id, "contest_id": contest_id}
        await session.execute(
            insert(problems_t),
            [build_insert_values(problems_t, problem, overrides=overrides)],
        )

        await _restore_test_cases(session, entry, new_id, zip_path, archive_index, testcase_dir, state)
        await _restore_validator(
            session, entry["custom_validator"], new_id, ProblemValidatorType(problem["validator_type"])
        )
        await _restore_language_limits(session, entry["language_limits"], new_id, format_version)
        await _restore_categories(session, entry["categories"], new_id)
        await _restore_sample_interactions(session, entry["sample_interactions"], new_id)
        await anyio.to_thread.run_sync(
            _write_statement,
            entry["dir"],
            new_id,
            zip_path,
            archive_index,
            statement_dir,
        )


async def _restore_test_cases(
    session: AsyncSession,
    entry: dict[str, Any],
    problem_id: str,
    zip_path: Path,
    archive_index: ArchiveIndex,
    testcase_dir: Path,
    state: RestoreState,
) -> None:
    directory = entry["dir"]
    checker = ProblemValidatorType(entry["problem"]["validator_type"]) is ProblemValidatorType.OUTPUT_CHECKER
    for test_case in entry["test_cases"]:
        new_id = str(uuid.uuid4())
        state.test_case_map[test_case["id"]] = new_id
        ordinal = int(test_case["ordinal"])
        state.test_case_ordinals[test_case["id"]] = ordinal
        names = testcase_member_names(ordinal, 3)
        input_name = f"{directory}/{names.input}"
        output_name = f"{directory}/{names.output}"
        reference_name = f"{directory}/{names.reference}"
        in_bytes = await anyio.to_thread.run_sync(read_member_bytes, zip_path, archive_index, input_name)
        out_bytes = (
            await anyio.to_thread.run_sync(read_member_bytes, zip_path, archive_index, output_name)
            if output_name in archive_index and (not checker or test_case["is_sample"])
            else None
        )
        in_size, out_size = await anyio.to_thread.run_sync(
            save_testcase_files, problem_id, ordinal, in_bytes, out_bytes, testcase_dir
        )
        reference_size = None
        if checker and reference_name in archive_index:
            data = await anyio.to_thread.run_sync(read_member_bytes, zip_path, archive_index, reference_name)
            reference_size = await anyio.to_thread.run_sync(
                save_testcase_reference, problem_id, ordinal, data, testcase_dir
            )
        overrides = {
            "id": new_id,
            "problem_id": problem_id,
            "input_size_bytes": in_size,
            "output_size_bytes": out_size,
            "reference_size_bytes": reference_size,
        }
        await session.execute(insert(test_cases_t), [build_insert_values(test_cases_t, test_case, overrides=overrides)])


async def _restore_validator(
    session: AsyncSession,
    validator: dict[str, Any] | None,
    problem_id: str,
    strategy: ProblemValidatorType,
) -> None:
    """Restore the active revision and any compiled candidate ready for publication.

    Integrity validation checks the archived strategy. Restore copies the
    problem's strategy so archives predating that column work as well.
    """
    if validator is None:
        return
    overrides: dict[str, Any] = {"problem_id": problem_id, "validator_type": strategy.value}
    if validator["candidate_state"] == CustomValidatorCandidateState.VALIDATED:
        overrides["candidate_token"] = str(uuid4())
    else:
        overrides.update(
            candidate_language_id=None,
            candidate_source=None,
            candidate_token=None,
            candidate_state=None,
            candidate_compile_log=None,
            candidate_validated_at=None,
        )
    await session.execute(insert(validators_t), [build_insert_values(validators_t, validator, overrides=overrides)])


async def _restore_language_limits(
    session: AsyncSession,
    limits: list[dict[str, Any]],
    problem_id: str,
    format_version: int,
) -> None:
    """Insert a problem's per-language limits, converting pre-v8 time limits.

    An archive below version 8 stored ``time_limit_ms`` as the budget shared by
    all of a test case's repetitions. Every row carries its own ``repetitions``
    -- this is a whole-table dump, so nothing is implicit here -- and the
    division rounds up, matching the schema migration, so a restore is never
    stricter than the contest that was archived.
    """
    convert = format_version < PER_RUN_TIME_LIMIT_VERSION
    for limit in limits:
        overrides: dict[str, object] = {"problem_id": problem_id}
        if convert:
            repetitions = max(1, int(limit["repetitions"]))
            overrides["time_limit_ms"] = ceil_div(int(limit["time_limit_ms"]), repetitions)
        await session.execute(
            insert(language_limits_t),
            [build_insert_values(language_limits_t, limit, overrides=overrides)],
        )


async def _restore_categories(session: AsyncSession, names: list[str], problem_id: str) -> None:
    if not names:
        return
    categories = await get_or_create_categories(session, names)
    if categories:
        await session.execute(
            insert(problem_categories_map_t),
            [{"problem_id": problem_id, "category_id": category.id} for category in categories],
        )


async def _restore_sample_interactions(
    session: AsyncSession,
    interactions: list[dict[str, Any]],
    problem_id: str,
) -> None:
    for interaction in interactions:
        await session.execute(
            insert(sample_interactions_t),
            [
                build_insert_values(
                    sample_interactions_t,
                    interaction,
                    overrides={"id": str(uuid.uuid4()), "problem_id": problem_id},
                )
            ],
        )


def _write_statement(
    directory: str,
    problem_id: str,
    zip_path: Path,
    archive_index: ArchiveIndex,
    statement_dir: Path,
) -> None:
    """Write the validated problem statement from its package directory."""
    markdown_name = f"{directory}/statement.md"
    if markdown_name in archive_index:
        markdown = read_member_bytes(zip_path, archive_index, markdown_name)
        try:
            text = markdown.decode("utf-8")
        except UnicodeDecodeError as exc:
            from .models import ContestBackupError

            raise ContestBackupError(f"Problem statement {markdown_name!r} is not UTF-8.") from exc
        save_md_statement(problem_id, text, statement_dir)
        return
    pdf_name = f"{directory}/statement.pdf"
    save_problem_statement(problem_id, read_member_bytes(zip_path, archive_index, pdf_name), statement_dir)
