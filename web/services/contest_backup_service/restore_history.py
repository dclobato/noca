#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Restore submissions, judgment history, clarifications, and tasks."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import Table, insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import (
    clarifications as clarifications_t,
)
from shared.db_schema import (
    human_submission_confirmations as confirmations_t,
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
    verdict_overrides as verdict_overrides_t,
)
from shared.enumerations import TERMINAL_JUDGMENT_STATUSES

from .models import RestoreState, remap_optional
from .serialization import build_insert_values


async def restore_submissions(
    session: AsyncSession,
    submissions: list[dict[str, Any]],
    state: RestoreState,
) -> None:
    """Restore submissions with problem and team references remapped."""
    for submission in submissions:
        new_id = str(uuid.uuid4())
        state.submission_map[submission["id"]] = new_id
        await session.execute(
            insert(submissions_t),
            [
                build_insert_values(
                    submissions_t,
                    submission,
                    overrides={
                        "id": new_id,
                        "problem_id": state.problem_map[submission["problem_id"]],
                        "team_id": state.user_map[submission["team_id"]],
                    },
                )
            ],
        )


async def restore_judgments(
    session: AsyncSession,
    judgments: list[dict[str, Any]],
    state: RestoreState,
    *,
    generation_by_submission: Mapping[str, int],
) -> None:
    """Restore judgments and grandfather legacy rows at their problem generation."""
    for entry in judgments:
        judgment = entry["judgment"]
        new_id = str(uuid.uuid4())
        state.judgment_map[judgment["id"]] = new_id
        original_submission_id = judgment["submission_id"]
        submission_id = state.submission_map[original_submission_id]
        overrides: dict[str, Any] = {"id": new_id, "submission_id": submission_id}
        if "test_data_generation" not in judgment and judgment["status"] in TERMINAL_JUDGMENT_STATUSES:
            overrides["test_data_generation"] = generation_by_submission[original_submission_id]
        await session.execute(insert(judgments_t), [build_insert_values(judgments_t, judgment, overrides=overrides)])
    # The related judgment can occur later in the archive. Build the full map
    # before inserting any audit children that reference it.
    for entry in judgments:
        judgment = entry["judgment"]
        await _restore_judgment_children(
            session,
            entry,
            state.judgment_map[judgment["id"]],
            state.submission_map[judgment["submission_id"]],
            state,
        )


async def _restore_judgment_children(
    session: AsyncSession,
    entry: dict[str, Any],
    judgment_id: str,
    submission_id: str,
    state: RestoreState,
) -> None:
    child_groups: tuple[tuple[str, Table, dict[str, dict[str, str]]], ...] = (
        ("test_results", test_results_t, {"test_case_id": state.test_case_map}),
        ("confirmations", confirmations_t, {"judge_id": state.user_map}),
        ("overrides", verdict_overrides_t, {"overridden_by": state.user_map}),
        ("interactive_attempts", interactive_attempts_t, {}),
        # Optional below OUTPUT_CHECKER_VERSION; absent means none.
        ("output_checker_attempts", checker_attempts_t, {}),
        ("audit", judgment_audit_t, {"actor_user_id": state.user_map}),
    )
    for key, table, remappings in child_groups:
        for row in entry.get(key, []):
            overrides: dict[str, Any] = {"id": str(uuid.uuid4()), "judgment_id": judgment_id}
            if "submission_id" in table.c:
                overrides["submission_id"] = submission_id
            if key == "test_results" and "test_case_ordinal" not in row:
                overrides["test_case_ordinal"] = state.test_case_ordinals[row["test_case_id"]]
            if key == "audit":
                # Global identities and batches (limit-change and failure-recovery)
                # are not portable contest content. Never link the clone to the
                # source instance; ``request_origin`` keeps the semantic origin.
                overrides.update(
                    actor_uberadmin_id=None,
                    source_batch_id=None,
                    recovery_batch_id=None,
                    related_judgment_id=remap_optional(state.judgment_map, row.get("related_judgment_id")),
                )
            for column, mapping in remappings.items():
                overrides[column] = remap_optional(mapping, row.get(column))
            if "contest_event_id" in table.c:
                # Events are restored first (restore order), so their new ids are known (#391).
                overrides["contest_event_id"] = remap_optional(state.event_map, row.get("contest_event_id"))
            await session.execute(insert(table), [build_insert_values(table, row, overrides=overrides)])


async def restore_clarifications(
    session: AsyncSession,
    clarifications: list[dict[str, Any]],
    state: RestoreState,
) -> None:
    """Restore clarifications and all actor references.

    ``is_announcement`` comes straight from the archive: the only supported version
    states it, and validation refused any archive that omits it, so there is nothing
    left to infer from the author's recorded role.

    ``acquired_at`` / ``acquired_timestamp_seconds`` are contest history for an
    *answered* clarification -- restored as archived, the same as ``answered_at``.
    For one still open, they describe a Valkey lock that is not restored along
    with it, so they are cleared: left archived, they would report a growing
    service time against a handler who no longer holds anything.
    """
    for clarification in clarifications:
        answered = clarification.get("answered_at") is not None
        new_id = str(uuid.uuid4())
        state.clarification_map[clarification["id"]] = new_id
        await session.execute(
            insert(clarifications_t),
            [
                build_insert_values(
                    clarifications_t,
                    clarification,
                    overrides={
                        "id": new_id,
                        "team_id": remap_optional(state.user_map, clarification["team_id"]),
                        "problem_id": remap_optional(state.problem_map, clarification.get("problem_id")),
                        "judge_id": remap_optional(state.user_map, clarification.get("judge_id")),
                        "hidden_by_judge_id": remap_optional(state.user_map, clarification.get("hidden_by_judge_id")),
                        "hidden_by_admin_id": remap_optional(state.user_map, clarification.get("hidden_by_admin_id")),
                        **({} if answered else {"acquired_at": None, "acquired_timestamp_seconds": None}),
                    },
                )
            ],
        )


async def restore_tasks(session: AsyncSession, tasks: list[dict[str, Any]], state: RestoreState) -> None:
    """Restore balloon acquisition history and remap its exact delivery links."""
    state.task_map.update({task["id"]: str(uuid.uuid4()) for task in tasks})
    # Insert referenced deliveries first to satisfy the self-referential FK.
    for task in sorted(tasks, key=lambda row: row.get("retrieval_delivery_id") is not None):
        keep_acquisition = task.get("finished_at") is not None or (
            "retrieval_delivery_id" in task and task["type"] in ("BALLOON", "FIRST_BALLOON", "REVOKE_BALLOON")
        )
        await session.execute(
            insert(tasks_t),
            [
                build_insert_values(
                    tasks_t,
                    task,
                    overrides={
                        "id": state.task_map[task["id"]],
                        "team_id": state.user_map[task["team_id"]],
                        "staff_id": remap_optional(state.user_map, task.get("staff_id")),
                        "problem_id": remap_optional(state.problem_map, task.get("problem_id")),
                        "retrieval_delivery_id": remap_optional(state.task_map, task.get("retrieval_delivery_id")),
                        **({} if keep_acquisition else {"acquired_at": None, "acquired_timestamp_seconds": None}),
                    },
                )
            ],
        )
