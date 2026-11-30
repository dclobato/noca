#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validate and restore announced rejudge state in contest archives."""

from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ORDINARY_REJUDGE_KINDS, REJUDGE_COMPLETION_KINDS, REJUDGE_KINDS, ContestEventKind
from shared.db_schema import pending_rejudges

from .event_validation import event_problem_ids
from .models import ContestBackupError, RestoreState
from .row_validation import require_exact_keys


def validate_rejudge_state(
    rows: list[dict[str, Any]],
    *,
    events: list[dict[str, Any]],
    clarifications: list[dict[str, Any]],
    submissions: list[dict[str, Any]],
    judgments: list[dict[str, Any]],
) -> None:
    """Require consistent system links, membership, and pending event/problem pairs."""
    system = {row["id"]: row["problem_id"] for row in clarifications if row.get("team_id") is None}
    linked: set[str] = set()
    announced: set[tuple[str, str]] = set()
    completed: set[tuple[str, str]] = set()
    ordinary_completed: set[tuple[str, str]] = set()
    for event in events:
        kind = ContestEventKind(event["kind"])
        if kind in REJUDGE_COMPLETION_KINDS:
            key = (event["caused_by_event_id"], event["problem_id"])
            if key in completed:
                raise ContestBackupError("Duplicate completion for a contest rejudge.")
            completed.add(key)
            if kind is ContestEventKind.REJUDGE_COMPLETED:
                ordinary_completed.add(key)
        if kind not in REJUDGE_KINDS | REJUDGE_COMPLETION_KINDS:
            continue
        scope = event_problem_ids(event)
        refs = event["payload"]["staff"].get("additional_announcements", [])
        primary = event.get("clarification_id")
        if primary is None and not refs and kind != ContestEventKind.REJUDGE_COMPLETED:
            continue  # A historical event recorded before rejudge announcements.
        if primary not in system:
            raise ContestBackupError("A rejudge must link to its system announcement.")
        pairs = [(system[primary], primary), *((ref["problem_id"], ref["clarification_id"]) for ref in refs)]
        if len(pairs) != len(scope) or {problem_id for problem_id, _ in pairs} != scope:
            raise ContestBackupError("Rejudge announcement problem scope does not match its event.")
        for problem_id, clarification_id in pairs:
            if system.get(clarification_id) != problem_id or clarification_id in linked:
                raise ContestBackupError("Invalid or repeated rejudge announcement link.")
            linked.add(clarification_id)
            if kind in ORDINARY_REJUDGE_KINDS:
                announced.add((event["id"], problem_id))
    if linked != system.keys():
        raise ContestBackupError("A system announcement is missing its contest rejudge event.")

    submission_problems = {row["id"]: row["problem_id"] for row in submissions}
    queued = {
        (audit["contest_event_id"], submission_problems[entry["judgment"]["submission_id"]])
        for entry in judgments
        for audit in entry["audit"]
        if audit.get("contest_event_id") and audit["event_type"] == "REJUDGE_REQUESTED"
    }
    seen: set[tuple[str, str]] = set()
    for row in rows:
        require_exact_keys(row, {"event_id", "problem_id"}, "pending rejudge")
        key = (row["event_id"], row["problem_id"])
        if not all(isinstance(part, str) for part in key) or key in seen:
            raise ContestBackupError("Invalid or repeated pending rejudge.")
        seen.add(key)
    if not announced <= queued or not ordinary_completed <= announced or seen != announced - completed:
        raise ContestBackupError("Pending rejudge state does not match its announced judgment work.")


async def restore_pending_rejudges(session: AsyncSession, rows: list[dict[str, Any]], state: RestoreState) -> None:
    """Restore pending work using the restored events and problems."""
    if rows:
        await session.execute(
            insert(pending_rejudges),
            [
                {"event_id": state.event_map[row["event_id"]], "problem_id": state.problem_map[row["problem_id"]]}
                for row in rows
            ],
        )
