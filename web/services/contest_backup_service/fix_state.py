#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validate and remap pending judging fixes in contest backups."""

from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind
from shared.db_schema import judging_fix_accepted_teams, judging_fixes
from shared.enumerations import RoleEnum

from .models import ContestBackupError, RestoreState
from .row_validation import require_exact_keys, require_reference, require_unique_strings


def validate_pending_fixes(
    rows: list[dict[str, Any]],
    *,
    events: list[dict[str, Any]],
    problems: list[dict[str, Any]],
    users: list[dict[str, Any]],
    submissions: list[dict[str, Any]],
    judgments: list[dict[str, Any]],
) -> None:
    """Require each pending fix to have its start, full membership, and valid baseline."""
    event_map = {row["id"]: row for row in events}
    problem_map = {row["problem"]["id"]: row["problem"] for row in problems}
    team_map = {row["id"]: row for row in users if row["role"] == RoleEnum.TEAM}
    problem_by_submission = {row["id"]: row["problem_id"] for row in submissions}
    completed = {
        row.get("caused_by_event_id") for row in events if row["kind"] == ContestEventKind.JUDGING_FIX_COMPLETED
    }
    count_by_event: dict[str, set[str]] = {}
    for entry in judgments:
        for audit in entry["audit"]:
            audit_event_id = audit.get("contest_event_id")
            if audit_event_id and audit["event_type"] == "REJUDGE_REQUESTED":
                count_by_event.setdefault(audit_event_id, set()).add(entry["judgment"]["submission_id"])

    seen: set[str] = set()
    for row in rows:
        require_exact_keys(row, {"event_id", "problem_id", "generation", "accepted_team_ids"}, "judging fix")
        event_id = require_reference(row["event_id"], event_map, "judging fix event")
        problem_id = require_reference(row["problem_id"], problem_map, "judging fix problem")
        event = event_map[event_id]
        generation = row["generation"]
        if (
            event_id in seen
            or event_id in completed
            or event["kind"] != ContestEventKind.JUDGING_FIX_STARTED
            or event["problem_id"] != problem_id
            or type(generation) is not int
            or not 0 <= generation <= problem_map[problem_id]["artifact_generation"]
        ):
            raise ContestBackupError("Invalid or duplicate pending judging fix.")
        seen.add(event_id)
        member_ids = count_by_event.get(event_id, set())
        if len(member_ids) != event["payload"]["public"].get("submission_count") or any(
            problem_by_submission[submission_id] != problem_id for submission_id in member_ids
        ):
            raise ContestBackupError("Pending judging fix membership does not match the start event.")
        require_unique_strings(row["accepted_team_ids"], "judging fix accepted teams")
        for team_id in row["accepted_team_ids"]:
            require_reference(team_id, team_map, "judging fix team")
    outstanding = {row["id"] for row in events if row["kind"] == ContestEventKind.JUDGING_FIX_STARTED} - completed
    if seen != outstanding:
        raise ContestBackupError("Pending judging fix state is missing from the backup.")


async def restore_pending_fixes(
    session: AsyncSession,
    rows: list[dict[str, Any]],
    state: RestoreState,
) -> None:
    """Restore the remapped operational state after events and submissions."""
    for row in rows:
        event_id = state.event_map[row["event_id"]]
        await session.execute(
            insert(judging_fixes).values(
                event_id=event_id,
                problem_id=state.problem_map[row["problem_id"]],
                generation=row["generation"],
            )
        )
        if teams := row["accepted_team_ids"]:
            await session.execute(
                insert(judging_fix_accepted_teams),
                [{"event_id": event_id, "team_id": state.user_map[team_id]} for team_id in teams],
            )
