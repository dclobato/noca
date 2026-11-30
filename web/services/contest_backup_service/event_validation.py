#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validate the contest event log of a backup archive (#391), before anything is written.

Presence decides below :data:`~.models.CONTEST_EVENTS_VERSION`, as for the other
version-10 additions: the ``contest_events.json`` member and the
``contest_event_id`` link may be absent (no events, NULL links) and are validated
when present; from that version on both are required. Every rule the database or the
live writer enforces is checked here too -- kind, allowed visibility, payload schema,
actor exclusivity, contest scope, in-archive references, one level of causes -- and the
links from audit and override rows must point at an event of the right kind and scope,
so a forged archive cannot publish a staff record or attach a history to the wrong
submission.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from shared.contest_event_payloads import ContestEventPayloadError, normalize_payload
from shared.contest_events import (
    CONSEQUENCE_KINDS,
    REJUDGE_KINDS,
    ContestEventKind,
    ContestEventReasonCategory,
    ContestEventVisibility,
    ordinary_rejudge_covers,
)
from shared.db_schema import contest_events

from .models import CONTEST_EVENTS_VERSION, ContestBackupError
from .row_validation import index_rows, validate_optional_reference, validate_optional_user_reference

LINK_COLUMN = "contest_event_id"
_BALLOON_KINDS = frozenset(
    {ContestEventKind.BALLOON_REVOKED, ContestEventKind.BALLOON_TASK_REMOVED, ContestEventKind.BALLOON_TASK_ADJUSTED}
)
_SUBMISSION_KINDS = frozenset({ContestEventKind.REJUDGE, ContestEventKind.VERDICT_OVERRIDE})


def link_optional_columns(format_version: int) -> set[str]:
    """Return ``{"contest_event_id"}`` for archives that may predate the link."""
    return {LINK_COLUMN} if format_version < CONTEST_EVENTS_VERSION else set()


def event_problem_ids(event: Mapping[str, Any]) -> set[str]:
    """Return the problems an archived event concerns: its column or a recovery batch's list."""
    ids = {event["problem_id"]} if event.get("problem_id") else set()
    staff = (event.get("payload") or {}).get("staff") or {}
    ids.update(staff.get("problem_ids") or [])
    return ids


def validate_contest_events(
    rows: list[dict[str, Any]] | None,
    *,
    format_version: int,
    contest_id: str,
    user_by_id: Mapping[str, Any],
    problem_by_id: Mapping[str, Any],
    submission_by_id: Mapping[str, dict[str, Any]],
    task_rows: list[dict[str, Any]],
    clarification_rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Validate every archived event and return them indexed by id.

    Raises:
        ContestBackupError: On any violation, including a missing member from v10 on.
    """
    if rows is None:
        if format_version >= CONTEST_EVENTS_VERSION:
            raise ContestBackupError("The backup is missing contest_events.json.")
        return {}
    task_ids = {str(row.get("id")) for row in task_rows}
    clarification_ids = {str(row.get("id")) for row in clarification_rows}
    events = index_rows(contest_events, rows, "contest event")
    for event_id, event in events.items():
        _validate_event(event_id, event, contest_id, user_by_id, problem_by_id, submission_by_id, task_ids,
                        clarification_ids)  # fmt: skip
    if format_version < CONTEST_EVENTS_VERSION and any(
        event["kind"] == ContestEventKind.REJUDGE_COMPLETED or event["payload"]["staff"].get("additional_announcements")
        for event in events.values()
    ):
        raise ContestBackupError("Rejudge announcements and completions require backup format 10.")
    for event_id, event in events.items():
        _validate_cause(event_id, event, events, submission_by_id)
    return events


def _validate_event(
    event_id: str,
    event: dict[str, Any],
    contest_id: str,
    user_by_id: Mapping[str, Any],
    problem_by_id: Mapping[str, Any],
    submission_by_id: Mapping[str, Any],
    task_ids: set[str],
    clarification_ids: set[str],
) -> None:
    if event.get("contest_id") != contest_id:
        raise ContestBackupError(f"Contest event {event_id!r} belongs to a different contest.")
    try:
        kind = ContestEventKind(event["kind"])
        visibility = ContestEventVisibility(event["visibility"])
        if event.get("reason_category") is not None:
            ContestEventReasonCategory(event["reason_category"])
        event["payload"] = normalize_payload(kind, visibility, event.get("payload"))
    except (ValueError, ContestEventPayloadError) as exc:
        raise ContestBackupError(f"Contest event {event_id!r} is invalid: {exc}") from exc
    if event["timestamp_seconds"] < 0:
        raise ContestBackupError(f"Contest event {event_id!r} has a negative contest time.")
    if event.get("actor_user_id") and event.get("actor_uberadmin_id"):
        raise ContestBackupError(f"Contest event {event_id!r} cannot have both actor identities.")
    validate_optional_user_reference(event.get("actor_user_id"), user_by_id, "contest event actor")
    validate_optional_user_reference(event.get("team_id"), user_by_id, "contest event team")
    validate_optional_reference(event.get("problem_id"), problem_by_id, "contest event problem")
    validate_optional_reference(event.get("submission_id"), submission_by_id, "contest event submission")
    for column, known in (("task_id", task_ids), ("clarification_id", clarification_ids)):
        if event.get(column) is not None and event[column] not in known:
            raise ContestBackupError(f"Contest event {event_id!r} references an unknown {column[:-3]}.")
    if any(problem_id not in problem_by_id for problem_id in event_problem_ids(event)):
        raise ContestBackupError(f"Contest event {event_id!r} references an unknown problem.")
    submission = submission_by_id.get(event["submission_id"]) if event.get("submission_id") else None
    if submission is not None:
        # References that each resolve can still disagree; a submission fixes its problem and team.
        for column, submission_column in (("problem_id", "problem_id"), ("team_id", "team_id")):
            if event.get(column) is not None and event[column] != submission.get(submission_column):
                raise ContestBackupError(f"Contest event {event_id!r} has a {column[:-3]} other than its submission's.")


def _validate_cause(
    event_id: str,
    event: dict[str, Any],
    events: Mapping[str, dict[str, Any]],
    submission_by_id: Mapping[str, dict[str, Any]],
) -> None:
    cause_id = event.get("caused_by_event_id")
    kind = ContestEventKind(event["kind"])
    if cause_id is None:
        standalone_balloon = kind in _BALLOON_KINDS and (
            (event.get("payload") or {}).get("staff", {}).get("task", {}).get("balloon_type") is not None
        )
        if kind in CONSEQUENCE_KINDS and not standalone_balloon:
            raise ContestBackupError(f"Contest event {event_id!r} must name its cause.")
        return
    cause = events.get(cause_id)
    if cause is None or cause_id == event_id or cause.get("caused_by_event_id") is not None:
        raise ContestBackupError(f"Contest event {event_id!r} must be caused by an archived primary event.")
    if kind is ContestEventKind.JUDGING_FIX_COMPLETED and (
        cause["kind"] != ContestEventKind.JUDGING_FIX_STARTED or cause["problem_id"] != event["problem_id"]
    ):
        raise ContestBackupError(f"Contest event {event_id!r} must link to a fix on the same problem.")
    if kind in _BALLOON_KINDS and (
        cause["kind"] not in REJUDGE_KINDS | {ContestEventKind.VERDICT_OVERRIDE}
        or event.get("problem_id") not in event_problem_ids(cause)
    ):
        raise ContestBackupError(f"Contest event {event_id!r} must link to a verdict change on the same problem.")
    if kind is ContestEventKind.REJUDGE_COMPLETED and (
        not event.get("problem_id")
        or not ordinary_rejudge_covers(
            cause["kind"], event["problem_id"], cause["problem_id"], cause["payload"]["staff"]
        )
        or event.get("clarification_id") is None
    ):
        raise ContestBackupError(f"Contest event {event_id!r} must link to an ordinary rejudge on the same problem.")
    if kind is ContestEventKind.OVERRIDE_SUPERSEDED:
        cause_kind = ContestEventKind(cause["kind"])
        if cause_kind not in REJUDGE_KINDS:
            raise ContestBackupError(f"Contest event {event_id!r} must be caused by a rejudge.")
        _require_scope(event_id, cause, event.get("submission_id"), submission_by_id)


def _require_scope(
    label: str,
    event: Mapping[str, Any],
    submission_id: str | None,
    submission_by_id: Mapping[str, dict[str, Any]],
) -> None:
    """Require ``submission_id`` to be the event's submission, or within its problems."""
    kind = ContestEventKind(event["kind"])
    if kind in _SUBMISSION_KINDS:
        if event.get("submission_id") != submission_id:
            raise ContestBackupError(f"{label} links to an event of a different submission.")
        return
    submission = submission_by_id.get(submission_id) if submission_id else None
    if submission is None or submission.get("problem_id") not in event_problem_ids(event):
        raise ContestBackupError(f"{label} links to an event of a different problem.")


def validate_audit_link(
    row: Mapping[str, Any],
    submission_id: str,
    events: Mapping[str, dict[str, Any]],
    submission_by_id: Mapping[str, dict[str, Any]],
) -> None:
    """Check a judgment audit row's event link: a rejudge or override of the same scope."""
    event_id = row.get(LINK_COLUMN)
    if event_id is None:
        return
    event = events.get(event_id)
    if event is None:
        raise ContestBackupError("Judgment audit links to an unknown contest event.")
    kind = ContestEventKind(event["kind"])
    if kind not in REJUDGE_KINDS and kind is not ContestEventKind.VERDICT_OVERRIDE:
        raise ContestBackupError("Judgment audit links to a contest event that changes no judgment.")
    if kind is ContestEventKind.VERDICT_OVERRIDE and row.get("event_source") != "model_hook":
        # Only the transition an override induces is linked to it; an explicit
        # rejudge request links to its rejudge event.
        raise ContestBackupError("Only a model-hook judgment audit may link to a verdict override event.")
    _require_scope("Judgment audit", event, submission_id, submission_by_id)


def validate_override_link(row: Mapping[str, Any], submission_id: str, events: Mapping[str, dict[str, Any]]) -> None:
    """Check a verdict override's event link: the ``VERDICT_OVERRIDE`` of the same submission."""
    event_id = row.get(LINK_COLUMN)
    if event_id is None:
        return
    event = events.get(event_id)
    if event is None or event["kind"] != ContestEventKind.VERDICT_OVERRIDE.value:
        raise ContestBackupError("Verdict override links to a contest event that is not its override.")
    if event.get("submission_id") != submission_id:
        raise ContestBackupError("Verdict override links to an event of a different submission.")
