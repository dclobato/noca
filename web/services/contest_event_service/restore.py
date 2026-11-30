#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The only inserter of contest events during a contest backup restore (#391).

Restored events keep their history -- kind, contest time, ``created_at``, actor label,
visibility, reason and payload -- and get new ids, with every reference remapped to
the restored rows. Rows the archive already validated
(``contest_backup_service.event_validation``) are inserted in the restore's own
transaction; nothing here commits.

Two values are not portable and are cleared, as the audit restore clears them: the
UberAdmin actor id (global identities are not part of a contest) and the source batch
id in the staff payload (batches are not restored). The problem ids a recovery batch
lists are remapped like any other problem reference.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import contest_events


def _remap(mapping: Mapping[str, str], value: Any) -> str | None:
    return mapping.get(value) if value is not None else None


def _portable_payload(
    payload: dict[str, Any], problem_map: Mapping[str, str], clarification_map: Mapping[str, str]
) -> dict[str, Any]:
    staff = dict(payload.get("staff") or {})
    if "batch_id" in staff:
        staff["batch_id"] = None
    if "problem_ids" in staff:
        staff["problem_ids"] = sorted(problem_map[problem_id] for problem_id in staff["problem_ids"])
    if refs := staff.get("additional_announcements"):
        staff["additional_announcements"] = [
            {
                "problem_id": problem_map[ref["problem_id"]],
                "clarification_id": clarification_map[ref["clarification_id"]],
            }
            for ref in refs
        ]
    return {"public": dict(payload.get("public") or {}), "staff": staff}


async def restore_contest_events(
    session: AsyncSession,
    rows: list[dict[str, Any]],
    *,
    contest_id: str,
    user_map: Mapping[str, str],
    problem_map: Mapping[str, str],
    submission_map: Mapping[str, str],
    task_map: Mapping[str, str],
    clarification_map: Mapping[str, str],
) -> dict[str, str]:
    """Insert validated archived events under the restored contest.

    Primary events are inserted before the consequences that name them.

    Args:
        session: The restore session; the caller commits.
        rows: The validated ``contest_events.json`` rows.
        contest_id: The restored contest.
        user_map: Old to new user ids.
        problem_map: Old to new problem ids.
        submission_map: Old to new submission ids.
        task_map: Old to new task ids.
        clarification_map: Old to new clarification ids.

    Returns:
        Old to new event ids, for the audit and override links.
    """
    event_map = {row["id"]: str(uuid.uuid4()) for row in rows}
    ordered = sorted(rows, key=lambda row: row.get("caused_by_event_id") is not None)
    for row in ordered:
        await session.execute(
            insert(contest_events),
            [
                {
                    "id": event_map[row["id"]],
                    "contest_id": contest_id,
                    "kind": row["kind"],
                    "timestamp_seconds": row["timestamp_seconds"],
                    "created_at": datetime.fromisoformat(row["created_at"]),
                    "actor_user_id": _remap(user_map, row.get("actor_user_id")),
                    "actor_uberadmin_id": None,
                    "actor_label": row["actor_label"],
                    "visibility": row["visibility"],
                    "reason_category": row.get("reason_category"),
                    "reason": row.get("reason"),
                    "problem_id": _remap(problem_map, row.get("problem_id")),
                    "submission_id": _remap(submission_map, row.get("submission_id")),
                    "team_id": _remap(user_map, row.get("team_id")),
                    "task_id": _remap(task_map, row.get("task_id")),
                    "clarification_id": _remap(clarification_map, row.get("clarification_id")),
                    "caused_by_event_id": _remap(event_map, row.get("caused_by_event_id")),
                    "payload": _portable_payload(row.get("payload") or {}, problem_map, clarification_map),
                }
            ],
        )
    return event_map
