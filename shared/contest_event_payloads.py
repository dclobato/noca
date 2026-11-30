#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Typed payload schemas of the contest event log (#391).

Every stored payload is ``{"public": {...}, "staff": {...}}``. The public part is
the only part a public reader may ever return, so each kind declares exactly which
fields it may hold, nested and typed, with unknown keys refused. A writer, a backup
restore and a public reader all go through :func:`normalize_payload`, so a value
that is not in the schema is never stored and never published.

Payloads carry snapshots (labels, letters, verdicts), not row ids, so a restored
archive does not need them remapped. The two exceptions are documented on their
fields: the non-portable source batch id, cleared on restore, and the problem ids of
a recovery batch, remapped on restore.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ValidationError

from shared.contest_event_payload_models import (
    BalloonAdjustmentStaff,
    BalloonStaff,
    BatchRef,
    ChiefJudgeChange,
    Empty,
    JudgingFixPublic,
    LimitBatchPublic,
    LimitsPublic,
    OverrideStaff,
    OverrideSupersededStaff,
    RecoveryBatchPublic,
    RecoveryBatchStaff,
    RejudgePublic,
    RejudgeStaff,
    SettingsPublic,
    SettingsStaff,
    StartedEarlyPublic,
    TimingPublic,
    TimingStaff,
    UserAddedStaff,
    UserUpdatedStaff,
)
from shared.contest_events import ContestEventKind, ContestEventVisibility, visibility_allowed

SCHEMAS: dict[ContestEventKind, tuple[type[BaseModel], type[BaseModel]]] = {
    ContestEventKind.REJUDGE: (RejudgePublic, RejudgeStaff),
    ContestEventKind.REJUDGE_COMPLETED: (Empty, Empty),
    ContestEventKind.REJUDGE_LIMIT_BATCH: (LimitBatchPublic, BatchRef),
    ContestEventKind.REJUDGE_RECOVERY_BATCH: (RecoveryBatchPublic, RecoveryBatchStaff),
    ContestEventKind.JUDGING_FIX_STARTED: (JudgingFixPublic, Empty),
    ContestEventKind.JUDGING_FIX_COMPLETED: (JudgingFixPublic, Empty),
    ContestEventKind.VERDICT_OVERRIDE: (Empty, OverrideStaff),
    ContestEventKind.OVERRIDE_SUPERSEDED: (Empty, OverrideSupersededStaff),
    ContestEventKind.USER_ADDED: (Empty, UserAddedStaff),
    ContestEventKind.USER_UPDATED: (Empty, UserUpdatedStaff),
    ContestEventKind.BALLOON_TASK_REMOVED: (Empty, BalloonStaff),
    ContestEventKind.BALLOON_REVOKED: (Empty, BalloonStaff),
    ContestEventKind.BALLOON_TASK_ADJUSTED: (Empty, BalloonAdjustmentStaff),
    ContestEventKind.CONTEST_ENDED_EARLY: (TimingPublic, TimingStaff),
    ContestEventKind.CONTEST_STARTED_EARLY: (StartedEarlyPublic, Empty),
    ContestEventKind.CONTEST_SETTINGS_CHANGED: (SettingsPublic, SettingsStaff),
    ContestEventKind.CHIEF_JUDGE_CHANGED: (Empty, ChiefJudgeChange),
    ContestEventKind.SCOREBOARD_RELEASED: (Empty, Empty),
    ContestEventKind.PROBLEM_SET_RELEASED: (Empty, Empty),
    ContestEventKind.PROBLEM_SET_WITHDRAWN: (Empty, Empty),
    ContestEventKind.LIMITS_CHANGED: (LimitsPublic, BatchRef),
}


class ContestEventPayloadError(ValueError):
    """Raised when a payload or its visibility breaks the kind's schema."""


def settings_visibility(public: dict[str, Any]) -> ContestEventVisibility:
    """Return the visibility a settings change must carry: public only when a public field changed.

    Args:
        public: The normalized public part of a ``CONTEST_SETTINGS_CHANGED`` payload.

    Returns:
        ``PUBLIC`` when the public part records a change, otherwise ``STAFF``.
    """
    return ContestEventVisibility.PUBLIC if public.get("changes") else ContestEventVisibility.STAFF


def normalize_payload(
    kind: ContestEventKind,
    visibility: ContestEventVisibility,
    payload: Any,
) -> dict[str, dict[str, Any]]:
    """Validate a stored or proposed payload against its kind and return its JSON form.

    Args:
        kind: The event kind.
        visibility: The visibility the event carries.
        payload: ``{"public": ..., "staff": ...}``; a missing part counts as empty.

    Returns:
        The normalized payload, with every part dumped in JSON mode.

    Raises:
        ContestEventPayloadError: When the payload is not an object, a part breaks its
            schema, the visibility is not allowed for the kind, or a settings change
            claims a visibility its public part does not support.
    """
    if not visibility_allowed(kind, visibility):
        raise ContestEventPayloadError(f"{kind.value} cannot be stored as {visibility.value}.")
    if not isinstance(payload, dict) or set(payload) - {"public", "staff"}:
        raise ContestEventPayloadError("A contest event payload must be an object with public and staff parts.")
    parts = {name: payload.get(name, {}) for name in ("public", "staff")}
    if any(not isinstance(part, dict) for part in parts.values()):
        # An explicit non-object part ([], "", 0, null) is refused rather than read as empty.
        raise ContestEventPayloadError("Contest event payload parts must be objects.")
    public_model, staff_model = SCHEMAS[kind]
    try:
        public = public_model.model_validate(parts["public"]).model_dump(mode="json")
        staff = staff_model.model_validate(parts["staff"]).model_dump(mode="json")
    except ValidationError as exc:
        raise ContestEventPayloadError(f"Invalid {kind.value} payload: {exc.errors()[0]['msg']}") from exc
    if kind is ContestEventKind.CONTEST_SETTINGS_CHANGED and settings_visibility(public) is not visibility:
        raise ContestEventPayloadError("A settings change is public exactly when a public field changed.")
    return {"public": public, "staff": staff}


def normalize_public_part(kind: ContestEventKind, public: Any) -> dict[str, Any]:
    """Validate only the public part of a stored payload, for a public reader.

    Args:
        kind: The event kind.
        public: The stored public part.

    Returns:
        The normalized public part.

    Raises:
        ContestEventPayloadError: When the part breaks the kind's public schema.
    """
    public_model, _ = SCHEMAS[kind]
    try:
        return public_model.model_validate(public if public is not None else {}).model_dump(mode="json")
    except ValidationError as exc:
        raise ContestEventPayloadError(f"Invalid public {kind.value} payload: {exc.errors()[0]['msg']}") from exc
