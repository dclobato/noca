#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Collect and render the JSON metadata members of a contest backup.

This module owns the read-side of the export: it queries the persisted replay
dataset for one contest and serializes it into the deterministic JSON members
that :mod:`web.services.contest_backup_service.export` writes into the archive.
The bulky per-problem package bytes are handled by the caller, not here.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from shared.db_schema import (
    clarifications as clarifications_t,
)
from shared.db_schema import (
    contest_events as contest_events_t,
)
from shared.db_schema import (
    contest_languages as contest_languages_t,
)
from shared.db_schema import (
    contests as contests_t,
)
from shared.db_schema import (
    human_submission_confirmations as confirmations_t,
)
from shared.db_schema import judging_fix_accepted_teams, judging_fixes, pending_rejudges
from shared.db_schema import (
    problem_categories as problem_categories_t,
)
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
    sites as sites_t,
)
from shared.db_schema import (
    submission_interactive_attempts as interactive_attempts_t,
)
from shared.db_schema import (
    submission_judgment_audit as judgment_audit_t,
)
from shared.db_schema import (
    submission_judgments as judgments_t,
)
from shared.db_schema import (
    submission_output_checker_attempts as checker_attempts_t,
)
from shared.db_schema import (
    submission_test_results as test_results_t,
)
from shared.db_schema import (
    submissions as submissions_t,
)
from shared.db_schema import (
    tasks as tasks_t,
)
from shared.db_schema import (
    test_cases as test_cases_t,
)
from shared.db_schema import (
    users as users_t,
)
from shared.db_schema import (
    users_media as users_media_t,
)
from shared.db_schema import (
    verdict_overrides as verdict_overrides_t,
)
from shared.enumerations import CustomValidatorCandidateState, ProblemValidatorType, TaskType
from shared.services.clarification_ownership import clarification_in_contest
from web.models.contest import Contest

from . import models as _models
from .models import (
    BALLOON_RECONCILIATION_VERSION,
    CONTEST_EVENTS_MEMBER,
    CONTEST_EVENTS_VERSION,
    JUDGING_FIXES_MEMBER,
    JUDGMENT_PROVENANCE_VERSION,
    OUTPUT_CHECKER_VERSION,
    PENDING_REJUDGES_MEMBER,
    ContestBackupError,
)
from .serialization import rows_to_dicts

_PASSWORD_HASH_COLUMN = "password_hash"

#: Anything that runs a Core select: the request session or the snapshot connection.
Reader = AsyncSession | AsyncConnection


async def _dump(session: Reader, stmt: Any) -> list[dict[str, Any]]:
    """Execute a Core select and serialize all rows to JSON-safe dicts."""
    return rows_to_dicts(list((await session.execute(stmt)).all()))


@asynccontextmanager
async def _snapshot(session: AsyncSession) -> AsyncIterator[AsyncConnection]:
    """Open a connection whose reads all see one database snapshot.

    The metadata members reference each other (an event names a user, an audit row
    names an event), and post-contest actions such as rejudges keep writing while an
    export runs. Read with separate statements in ``READ COMMITTED``, a row committed
    between two queries could leave a dangling reference that the importer refuses
    (#391). PostgreSQL gets ``REPEATABLE READ``; SQLite (tests) reads one consistent
    file already.
    """
    bind = session.bind
    engine = bind if isinstance(bind, AsyncEngine) else bind.engine
    async with engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            connection = await connection.execution_options(isolation_level="REPEATABLE READ")
        async with connection.begin():
            yield connection


async def gather_json_members(
    session: AsyncSession,
    contest: Contest,
    *,
    include_password_hashes: bool,
    include_media: bool,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Collect the historical replay rows from one snapshot and render the JSON members.

    Returns:
        A ``(members, problems_payload)`` pair: the JSON archive members keyed by
        filename, and the per-problem payload the caller uses to append the bulky
        package folders.
    """
    async with _snapshot(session) as connection:
        return await _gather_members(
            connection, contest, include_password_hashes=include_password_hashes, include_media=include_media
        )


async def _gather_members(
    session: Reader,
    contest: Contest,
    *,
    include_password_hashes: bool,
    include_media: bool,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Collect the historical replay rows and render the JSON members.

    Returns:
        A ``(members, problems_payload)`` pair: the JSON archive members keyed by
        filename, and the per-problem payload the caller uses to append the bulky
        package folders.
    """
    contest_dict = rows_to_dicts(
        list((await session.execute(select(contests_t).where(contests_t.c.id == contest.id))).all())
    )[0]

    problems_payload = await _build_problems_payload(session, contest.id)
    problem_ids = [entry["problem"]["id"] for entry in problems_payload]

    user_rows = await _dump(session, select(users_t).where(users_t.c.contest_id == contest.id))
    user_ids = [u["id"] for u in user_rows]
    if not include_password_hashes:
        for user in user_rows:
            user.pop(_PASSWORD_HASH_COLUMN, None)

    site_rows = await _dump(session, select(sites_t).where(sites_t.c.contest_id == contest.id))
    language_ids = list(
        (
            await session.execute(
                select(contest_languages_t.c.language_id).where(contest_languages_t.c.contest_id == contest.id)
            )
        ).scalars()
    )

    submission_rows = (
        await _dump(session, select(submissions_t).where(submissions_t.c.problem_id.in_(problem_ids)))
        if problem_ids
        else []
    )
    submission_ids = [s["id"] for s in submission_rows]
    # Read at call time, so the stamp and every gate agree (and tests can patch it).
    format_version = _models.FORMAT_VERSION
    include_events = format_version >= CONTEST_EVENTS_VERSION
    judgments_payload = await _build_judgments_payload(session, submission_ids, format_version=format_version)

    clarification_rows = await _dump(session, select(clarifications_t).where(clarification_in_contest(contest.id)))
    rejudge_rows = await _dump(session, select(pending_rejudges).where(pending_rejudges.c.problem_id.in_(problem_ids)))
    if not include_events and (rejudge_rows or any(row["team_id"] is None for row in clarification_rows)):
        raise ContestBackupError("System announcements and pending rejudges require backup format 10.")
    task_rows = await _dump(session, select(tasks_t).where(tasks_t.c.team_id.in_(user_ids))) if user_ids else []

    if format_version < BALLOON_RECONCILIATION_VERSION:
        for row in task_rows:
            row.pop("retrieval_delivery_id")

    fix_rows = await _dump(session, select(judging_fixes).where(judging_fixes.c.problem_id.in_(problem_ids)))
    if format_version < JUDGMENT_PROVENANCE_VERSION:
        if fix_rows or any(row["type"] == TaskType.REVOKE_BALLOON.value or row["balloon_revoked"] for row in task_rows):
            raise ContestBackupError("This contest needs backup format 10 to preserve its judging fixes and balloons.")
        for row in task_rows:
            row.pop("balloon_revoked")
        for entry in problems_payload:
            validator = entry["custom_validator"]
            if validator is not None and validator["candidate_state"] == CustomValidatorCandidateState.VALIDATED.value:
                raise ContestBackupError("An unpublished compiled judging revision requires backup format 10.")

    manifest = {
        "format_version": format_version,
        "exported_at": datetime.now(UTC).isoformat(),
        "includes": {
            "include_password_hashes": include_password_hashes,
            "include_media": include_media,
        },
        "contest": contest_dict,
        "sites": site_rows,
        "language_ids": language_ids,
        "problems": [
            {"original_id": problem["problem"]["id"], "ordinal": problem["problem"]["ordinal"], "dir": problem["dir"]}
            for problem in problems_payload
        ],
    }

    members: dict[str, str] = {
        "manifest.json": _json(manifest),
        "problems.json": _json(problems_payload),
        "users.json": _json(user_rows),
        "submissions.json": _json(submission_rows),
        "judgments.json": _json(judgments_payload),
        "clarifications.json": _json(clarification_rows),
        "tasks.json": _json(task_rows),
    }
    if include_events:
        event_rows = await _dump(
            session,
            select(contest_events_t)
            .where(contest_events_t.c.contest_id == contest.id)
            .order_by(contest_events_t.c.timestamp_seconds, contest_events_t.c.created_at, contest_events_t.c.id),
        )
        members[CONTEST_EVENTS_MEMBER] = _json(event_rows)
    if format_version >= JUDGMENT_PROVENANCE_VERSION:
        fix_ids = [row["event_id"] for row in fix_rows]
        baseline = _group(
            await _dump(
                session, select(judging_fix_accepted_teams).where(judging_fix_accepted_teams.c.event_id.in_(fix_ids))
            ),
            "event_id",
        )
        for row in fix_rows:
            row["accepted_team_ids"] = [team["team_id"] for team in baseline.get(row["event_id"], [])]
        members[JUDGING_FIXES_MEMBER] = _json(fix_rows)
        members[PENDING_REJUDGES_MEMBER] = _json(rejudge_rows)

    if include_media:
        media_rows = (
            await _dump(session, select(users_media_t).where(users_media_t.c.user_id.in_(user_ids))) if user_ids else []
        )
        members["media.json"] = _json(media_rows)

    return members, problems_payload


async def _build_problems_payload(session: Reader, contest_id: str) -> list[dict[str, Any]]:
    """Serialize per-problem DB metadata (no bulky bytes; those go in the folder)."""
    problem_rows = await _dump(session, select(problems_t).where(problems_t.c.contest_id == contest_id))
    problem_ids = [problem["id"] for problem in problem_rows]
    if not problem_ids:
        return []
    test_cases = await _dump(session, select(test_cases_t).where(test_cases_t.c.problem_id.in_(problem_ids)))
    validators = await _dump(session, select(validators_t).where(validators_t.c.problem_id.in_(problem_ids)))
    limits = await _dump(session, select(language_limits_t).where(language_limits_t.c.problem_id.in_(problem_ids)))
    interactions = await _dump(
        session, select(sample_interactions_t).where(sample_interactions_t.c.problem_id.in_(problem_ids))
    )
    categories = (
        await session.execute(
            select(problem_categories_map_t.c.problem_id, problem_categories_t.c.name)
            .join(
                problem_categories_t,
                problem_categories_map_t.c.category_id == problem_categories_t.c.id,
            )
            .where(problem_categories_map_t.c.problem_id.in_(problem_ids))
        )
    ).all()

    tc_by_problem = _group(test_cases, "problem_id")
    limits_by_problem = _group(limits, "problem_id")
    interactions_by_problem = _group(interactions, "problem_id")
    validators_by_problem = {v["problem_id"]: v for v in validators}
    categories_by_problem: dict[str, list[str]] = {}
    for problem_id, name in categories:
        categories_by_problem.setdefault(problem_id, []).append(name)

    payload: list[dict[str, Any]] = []
    for problem in sorted(problem_rows, key=lambda item: item["ordinal"]):
        cases = sorted(tc_by_problem.get(problem["id"], []), key=lambda item: item["ordinal"])
        if (
            _models.FORMAT_VERSION < OUTPUT_CHECKER_VERSION
            and problem["validator_type"] != ProblemValidatorType.OUTPUT_CHECKER
        ):
            for case in cases:
                case.pop("reference_size_bytes")
        payload.append(
            {
                "problem": problem,
                "dir": f"problems/{int(problem['ordinal']):03d}",
                "test_cases": cases,
                "language_limits": limits_by_problem.get(problem["id"], []),
                "sample_interactions": sorted(
                    interactions_by_problem.get(problem["id"], []), key=lambda item: item["ordinal"]
                ),
                "custom_validator": validators_by_problem.get(problem["id"]),
                "categories": categories_by_problem.get(problem["id"], []),
            }
        )
    return payload


async def _build_judgments_payload(
    session: Reader, submission_ids: list[str], *, format_version: int
) -> list[dict[str, Any]]:
    """Serialize the FULL judgment history plus all judgment child rows.

    Below ``CONTEST_EVENTS_VERSION`` the released archive shape has no
    ``contest_event_id`` on audit and override rows. Older formats also omit
    the snapshot generation.
    """
    if not submission_ids:
        return []
    judgments = await _dump(session, select(judgments_t).where(judgments_t.c.submission_id.in_(submission_ids)))
    if format_version < JUDGMENT_PROVENANCE_VERSION:
        for judgment in judgments:
            judgment.pop("test_data_generation", None)
    judgment_ids = [j["id"] for j in judgments]
    if not judgment_ids:
        return []

    test_results = _group(
        await _dump(session, select(test_results_t).where(test_results_t.c.judgment_id.in_(judgment_ids))),
        "judgment_id",
    )
    confirmations = _group(
        await _dump(session, select(confirmations_t).where(confirmations_t.c.judgment_id.in_(judgment_ids))),
        "judgment_id",
    )
    overrides = _group(
        await _dump(session, select(verdict_overrides_t).where(verdict_overrides_t.c.judgment_id.in_(judgment_ids))),
        "judgment_id",
    )
    attempts = _group(
        await _dump(
            session, select(interactive_attempts_t).where(interactive_attempts_t.c.judgment_id.in_(judgment_ids))
        ),
        "judgment_id",
    )
    checker_attempts = _group(
        await _dump(session, select(checker_attempts_t).where(checker_attempts_t.c.judgment_id.in_(judgment_ids))),
        "judgment_id",
    )
    audits = _group(
        await _dump(session, select(judgment_audit_t).where(judgment_audit_t.c.judgment_id.in_(judgment_ids))),
        "judgment_id",
    )
    if format_version < JUDGMENT_PROVENANCE_VERSION:
        for group in test_results.values():
            for result in group:
                if result["test_case_id"] is None:
                    raise ContestBackupError("Historical results for removed cases require backup format 10.")
                result.pop("test_case_ordinal")
    if format_version < CONTEST_EVENTS_VERSION:
        for group in (*overrides.values(), *audits.values()):
            for row in group:
                row.pop("contest_event_id", None)

    return [
        {
            "judgment": judgment,
            "test_results": test_results.get(judgment["id"], []),
            "confirmations": confirmations.get(judgment["id"], []),
            "overrides": overrides.get(judgment["id"], []),
            "interactive_attempts": attempts.get(judgment["id"], []),
            "output_checker_attempts": checker_attempts.get(judgment["id"], []),
            "audit": audits.get(judgment["id"], []),
        }
        for judgment in judgments
    ]


def _group(rows: list[dict[str, Any]], key: str) -> dict[str, list[dict[str, Any]]]:
    """Group serialized rows by a foreign-key column value."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row[key], []).append(row)
    return grouped


def _json(value: Any) -> str:
    """Render a JSON archive member deterministically."""
    return json.dumps(value, ensure_ascii=False, indent=2)
