#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest backups carry output-checker attempts and internal-failure results (#381, #8).

When reading archives below format 10, presence
decides: a present key or column is validated and restored, an absent one
defaults to none, and from ``OUTPUT_CHECKER_VERSION`` on both are required.
"""

from __future__ import annotations

import json
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import submission_judgments, submission_output_checker_attempts, submission_test_results
from tests.web.test_contest_backup_service import _export, _restore, _seed_contest
from web.models import Contest, UberAdmin
from web.services.contest_backup_service import ContestBackupError
from web.services.contest_backup_service import models as backup_models
from web.services.contest_backup_service.checker_attempt_validation import (
    optional_judgment_keys,
    validate_test_result_row,
)
from web.services.contest_backup_service.models import FORMAT_VERSION, OUTPUT_CHECKER_VERSION

JUDGMENTS_MEMBER = "judgments.json"
MANIFEST_MEMBER = "manifest.json"


async def _seed(session: AsyncSession, uberadmin: UberAdmin) -> Contest:
    """The standard backup contest, plus checker attempts and an internal-failure result."""
    contest = await _seed_contest(session, uberadmin)
    now = datetime.now(UTC)
    test_case_id = (
        await session.execute(
            select(submission_test_results.c.test_case_id).where(submission_test_results.c.id == "tr-1")
        )
    ).scalar_one()
    await session.execute(
        insert(submission_test_results).values(
            id="tr-internal",
            judgment_id="judg-old",
            test_case_id=test_case_id,
            test_case_ordinal=1,
            verdict=None,
            internal_failure=True,
            stdout_excerpt="42\n",
            created_at=now,
        )
    )
    for number, verdict, reason, signal_number in ((1, None, "signal", 11), (2, "AC", None, None)):
        await session.execute(
            insert(submission_output_checker_attempts).values(
                id=f"oca-{number}",
                judgment_id="judg-new",
                test_case_ordinal=2,
                attempt_number=number,
                exit_code=0 if verdict else None,
                exit_signal=signal_number,
                wall_time_ms=5,
                memory_kb=900,
                stdout_bytes=12,
                stdout_excerpt="Accepted\n" if verdict else "",
                stdout_truncated=False,
                stderr_excerpt="" if verdict else "Segmentation fault",
                checker_verdict=verdict,
                failure_reason=reason,
                created_at=now,
            )
        )
    await session.commit()
    return contest


def _rewrite(
    source: Path, target: Path, *, version: int | None, change: Callable[[list[dict[str, Any]]], None]
) -> Path:
    with zipfile.ZipFile(source) as archive, zipfile.ZipFile(target, "w") as output:
        for info in archive.infolist():
            data = archive.read(info.filename)
            if info.filename == MANIFEST_MEMBER and version is not None:
                manifest = json.loads(data)
                manifest["format_version"] = version
                data = json.dumps(manifest).encode()
            elif info.filename == JUDGMENTS_MEMBER:
                entries = json.loads(data)
                change(entries)
                data = json.dumps(entries).encode()
            output.writestr(info.filename, data)
    return target


async def _restored_rows(session: AsyncSession, contest: Contest) -> tuple[list[Any], list[Any]]:
    from shared.db_schema import submissions

    judgment_ids = (
        select(submission_judgments.c.id)
        .join(submissions, submissions.c.id == submission_judgments.c.submission_id)
        .where(submissions.c.problem_id.in_(select_problem_ids(contest)))
    )
    attempts = (
        (
            await session.execute(
                select(submission_output_checker_attempts)
                .where(submission_output_checker_attempts.c.judgment_id.in_(judgment_ids))
                .order_by(submission_output_checker_attempts.c.attempt_number)
            )
        )
        .mappings()
        .all()
    )
    results = (
        (
            await session.execute(
                select(submission_test_results).where(submission_test_results.c.judgment_id.in_(judgment_ids))
            )
        )
        .mappings()
        .all()
    )
    return list(attempts), list(results)


def select_problem_ids(contest: Contest) -> Any:
    from shared.db_schema import problems

    return select(problems.c.id).where(problems.c.contest_id == contest.id)


async def test_a_current_backup_round_trips_checker_attempts_and_internal_failures(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed(session, uberadmin)

    restored = await _restore(session, await _export(session, contest, tmp_path), uberadmin)
    attempts, results = await _restored_rows(session, restored)

    assert FORMAT_VERSION >= OUTPUT_CHECKER_VERSION
    assert [(row["attempt_number"], row["checker_verdict"], row["failure_reason"]) for row in attempts] == [
        (1, None, "signal"),
        (2, "AC", None),
    ]
    assert attempts[0]["stderr_excerpt"] == "Segmentation fault"
    internal = [row for row in results if row["internal_failure"]]
    assert len(internal) == 1 and internal[0]["verdict"] is None and internal[0]["stdout_excerpt"] == "42\n"
    assert all(row["verdict"] is not None for row in results if not row["internal_failure"])


async def test_a_legacy_archive_without_the_new_fields_restores_without_them(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backup_models, "FORMAT_VERSION", 9)
    contest = await _seed_contest(session, uberadmin)
    await session.commit()

    def strip(entries: list[dict[str, Any]]) -> None:
        for entry in entries:
            entry.pop("output_checker_attempts", None)
            for row in entry["test_results"]:
                row.pop("internal_failure", None)

    old = _rewrite(await _export(session, contest, tmp_path), tmp_path / "old.zip", version=9, change=strip)
    attempts, results = await _restored_rows(session, await _restore(session, old, uberadmin))

    assert attempts == []
    assert results and not any(row["internal_failure"] for row in results)


def _break(mutation: Callable[[dict[str, Any]], None]) -> Callable[[list[dict[str, Any]]], None]:
    def change(entries: list[dict[str, Any]]) -> None:
        entry = next(entry for entry in entries if entry["output_checker_attempts"])
        mutation(entry)

    return change


@pytest.mark.parametrize(
    "mutation",
    [
        lambda entry: entry["output_checker_attempts"][0].update(checker_verdict="AC"),  # verdict and reason
        lambda entry: entry["output_checker_attempts"][0].update(failure_reason=None),  # neither
        lambda entry: entry["output_checker_attempts"][1].update(checker_verdict="TLE"),
        lambda entry: entry["output_checker_attempts"][1].update(attempt_number=1),  # duplicate number
        lambda entry: entry["output_checker_attempts"][0].update(failure_reason="staging"),  # with process fields
        lambda entry: entry.update(output_checker_attempts="not-a-list"),
        lambda entry: next(row for row in entry["test_results"]).update(verdict=None),  # null verdict, no flag
    ],
    ids=["both", "neither", "bad-verdict", "duplicate", "staging-with-process", "not-a-list", "null-verdict"],
)
async def test_a_malformed_checker_row_is_refused_before_restore(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, mutation: Callable[[dict[str, Any]], None]
) -> None:
    contest = await _seed(session, uberadmin)
    bad = _rewrite(
        await _export(session, contest, tmp_path), tmp_path / "bad.zip", version=None, change=_break(mutation)
    )

    with pytest.raises(ContestBackupError):
        await _restore(session, bad, uberadmin, slug="never")


def test_from_the_checker_version_on_both_fields_are_required() -> None:
    """Version 10 requires the checker attempt and internal failure fields."""
    assert optional_judgment_keys(OUTPUT_CHECKER_VERSION - 1) == {"output_checker_attempts"}
    assert optional_judgment_keys(OUTPUT_CHECKER_VERSION) == set()
    row = {
        "id": "tr",
        "judgment_id": "j",
        "test_case_id": "tc",
        "verdict": "AC",
        "wall_time_ms": None,
        "memory_kb": None,
        "exit_code": None,
        "exit_signal": None,
        "stdout_excerpt": None,
        "stderr_excerpt": None,
        "created_at": "2026-11-22T00:00:00+00:00",
    }
    assert validate_test_result_row(dict(row), "j", OUTPUT_CHECKER_VERSION - 1)["verdict"] == "AC"
    with pytest.raises(ContestBackupError, match="missing columns: internal_failure"):
        validate_test_result_row(dict(row), "j", OUTPUT_CHECKER_VERSION)
