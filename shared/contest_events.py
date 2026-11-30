#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Kinds, visibility and reason categories of the contest event log (#391).

The contest event log records every unusual change to a contest: anything outside
the normal submit, judge and answer flow. This module holds the vocabulary and the
visibility policy every reader and writer shares. The per-kind payload schemas live
in :mod:`shared.contest_event_payloads`.

The policy is fixed per kind so no caller can publish a staff-only record: a writer,
a backup restore and a public reader all check :data:`KIND_ALLOWED_VISIBILITY`.
"""

from __future__ import annotations

from enum import StrEnum


class ContestEventKind(StrEnum):
    """What happened. The value is stored in ``contest_events.kind``."""

    REJUDGE = "REJUDGE"
    REJUDGE_COMPLETED = "REJUDGE_COMPLETED"
    REJUDGE_LIMIT_BATCH = "REJUDGE_LIMIT_BATCH"
    REJUDGE_RECOVERY_BATCH = "REJUDGE_RECOVERY_BATCH"
    JUDGING_FIX_STARTED = "JUDGING_FIX_STARTED"
    JUDGING_FIX_COMPLETED = "JUDGING_FIX_COMPLETED"
    VERDICT_OVERRIDE = "VERDICT_OVERRIDE"
    OVERRIDE_SUPERSEDED = "OVERRIDE_SUPERSEDED"
    USER_ADDED = "USER_ADDED"
    USER_UPDATED = "USER_UPDATED"
    BALLOON_TASK_REMOVED = "BALLOON_TASK_REMOVED"
    BALLOON_REVOKED = "BALLOON_REVOKED"
    BALLOON_TASK_ADJUSTED = "BALLOON_TASK_ADJUSTED"
    CONTEST_ENDED_EARLY = "CONTEST_ENDED_EARLY"
    CONTEST_STARTED_EARLY = "CONTEST_STARTED_EARLY"
    CONTEST_SETTINGS_CHANGED = "CONTEST_SETTINGS_CHANGED"
    CHIEF_JUDGE_CHANGED = "CHIEF_JUDGE_CHANGED"
    SCOREBOARD_RELEASED = "SCOREBOARD_RELEASED"
    PROBLEM_SET_RELEASED = "PROBLEM_SET_RELEASED"
    PROBLEM_SET_WITHDRAWN = "PROBLEM_SET_WITHDRAWN"
    LIMITS_CHANGED = "LIMITS_CHANGED"


class ContestEventVisibility(StrEnum):
    """Who may see an event: everyone, or contest staff only."""

    PUBLIC = "public"
    STAFF = "staff"


class ContestEventReasonCategory(StrEnum):
    """Why judging data or limits changed, where a category applies."""

    TEST_CASES = "test_cases"
    VALIDATOR = "validator"
    CHECKER_COMPARATOR = "checker_comparator"
    LIMITS = "limits"
    OTHER = "other"


_PUBLIC = frozenset({ContestEventVisibility.PUBLIC})
_STAFF = frozenset({ContestEventVisibility.STAFF})
_EITHER = frozenset(ContestEventVisibility)

#: The visibilities each kind may be stored with. Every rejudge is public (#359
#: decision, owner decision U2 on #391) through the projection the reader builds;
#: overrides, user changes and balloon tasks name teams and stay staff-only.
KIND_ALLOWED_VISIBILITY: dict[ContestEventKind, frozenset[ContestEventVisibility]] = {
    ContestEventKind.REJUDGE: _PUBLIC,
    ContestEventKind.REJUDGE_COMPLETED: _PUBLIC,
    ContestEventKind.REJUDGE_LIMIT_BATCH: _PUBLIC,
    ContestEventKind.REJUDGE_RECOVERY_BATCH: _PUBLIC,
    ContestEventKind.JUDGING_FIX_STARTED: _PUBLIC,
    ContestEventKind.JUDGING_FIX_COMPLETED: _PUBLIC,
    ContestEventKind.VERDICT_OVERRIDE: _STAFF,
    ContestEventKind.OVERRIDE_SUPERSEDED: _STAFF,
    ContestEventKind.USER_ADDED: _STAFF,
    ContestEventKind.USER_UPDATED: _STAFF,
    ContestEventKind.BALLOON_TASK_REMOVED: _STAFF,
    ContestEventKind.BALLOON_REVOKED: _STAFF,
    ContestEventKind.BALLOON_TASK_ADJUSTED: _STAFF,
    ContestEventKind.CONTEST_ENDED_EARLY: _PUBLIC,
    ContestEventKind.CONTEST_STARTED_EARLY: _PUBLIC,
    ContestEventKind.CONTEST_SETTINGS_CHANGED: _EITHER,
    ContestEventKind.CHIEF_JUDGE_CHANGED: _STAFF,
    ContestEventKind.SCOREBOARD_RELEASED: _PUBLIC,
    ContestEventKind.PROBLEM_SET_RELEASED: _PUBLIC,
    ContestEventKind.PROBLEM_SET_WITHDRAWN: _PUBLIC,
    ContestEventKind.LIMITS_CHANGED: _PUBLIC,
}

#: Kinds whose free-text reason is written for the public. Every other reason is
#: staff text: an individual rejudge or a recovery reason routinely names a team.
PUBLIC_REASON_KINDS: frozenset[ContestEventKind] = frozenset(
    {ContestEventKind.JUDGING_FIX_STARTED, ContestEventKind.JUDGING_FIX_COMPLETED}
)

#: Kinds whose actor label the public projection shows ("by whom", #392).
PUBLIC_ACTOR_KINDS: frozenset[ContestEventKind] = frozenset(
    kind for kind, allowed in KIND_ALLOWED_VISIBILITY.items() if ContestEventVisibility.PUBLIC in allowed
)

#: Consequences of a primary event. Typed balloon changes can also come from normal judging.
CONSEQUENCE_KINDS: frozenset[ContestEventKind] = frozenset(
    {
        ContestEventKind.OVERRIDE_SUPERSEDED,
        ContestEventKind.REJUDGE_COMPLETED,
        ContestEventKind.JUDGING_FIX_COMPLETED,
        ContestEventKind.BALLOON_TASK_REMOVED,
        ContestEventKind.BALLOON_REVOKED,
        ContestEventKind.BALLOON_TASK_ADJUSTED,
    }
)

#: Kinds a consequence may name as its cause.
REJUDGE_KINDS: frozenset[ContestEventKind] = frozenset(
    {
        ContestEventKind.REJUDGE,
        ContestEventKind.REJUDGE_LIMIT_BATCH,
        ContestEventKind.REJUDGE_RECOVERY_BATCH,
        ContestEventKind.JUDGING_FIX_STARTED,
    }
)

ORDINARY_REJUDGE_KINDS = REJUDGE_KINDS - {ContestEventKind.JUDGING_FIX_STARTED}
REJUDGE_COMPLETION_KINDS = frozenset({ContestEventKind.JUDGING_FIX_COMPLETED, ContestEventKind.REJUDGE_COMPLETED})


def ordinary_rejudge_covers(kind: str, problem_id: str, primary: str | None, staff: object) -> bool:
    """Check whether an ordinary rejudge has the given problem in its scope."""
    if kind not in ORDINARY_REJUDGE_KINDS:
        return False
    if primary == problem_id:
        return True
    if kind != ContestEventKind.REJUDGE_RECOVERY_BATCH or not isinstance(staff, dict):
        return False
    related = staff.get("problem_ids")
    return isinstance(related, list) and problem_id in related


#: The only kind that may be written before the contest starts: it is the start.
PRE_START_KINDS: frozenset[ContestEventKind] = frozenset({ContestEventKind.CONTEST_STARTED_EARLY})

#: Maximum length of a stored free-text reason.
MAX_REASON_CHARS = 1000

#: Human-readable labels for reports.
KIND_LABELS: dict[ContestEventKind, str] = {
    ContestEventKind.REJUDGE: "Rejudge",
    ContestEventKind.REJUDGE_COMPLETED: "Rejudge completed",
    ContestEventKind.REJUDGE_LIMIT_BATCH: "Rejudge after a limit change",
    ContestEventKind.REJUDGE_RECOVERY_BATCH: "Recovery of failed judgments",
    ContestEventKind.JUDGING_FIX_STARTED: "Judging data fixed",
    ContestEventKind.JUDGING_FIX_COMPLETED: "Rejudge after a fix completed",
    ContestEventKind.VERDICT_OVERRIDE: "Verdict override",
    ContestEventKind.OVERRIDE_SUPERSEDED: "Override superseded by a rejudge",
    ContestEventKind.USER_ADDED: "User added",
    ContestEventKind.USER_UPDATED: "User updated",
    ContestEventKind.BALLOON_TASK_REMOVED: "Balloon task removed",
    ContestEventKind.BALLOON_REVOKED: "Balloon revocation issued",
    ContestEventKind.BALLOON_TASK_ADJUSTED: "Balloon delivery adjusted",
    ContestEventKind.CONTEST_ENDED_EARLY: "Contest ended early",
    ContestEventKind.CONTEST_STARTED_EARLY: "Contest started early",
    ContestEventKind.CONTEST_SETTINGS_CHANGED: "Contest settings changed",
    ContestEventKind.CHIEF_JUDGE_CHANGED: "Chief judge changed",
    ContestEventKind.SCOREBOARD_RELEASED: "Final scoreboard released",
    ContestEventKind.PROBLEM_SET_RELEASED: "Problem set published",
    ContestEventKind.PROBLEM_SET_WITHDRAWN: "Problem set withdrawn",
    ContestEventKind.LIMITS_CHANGED: "Limits changed",
}

REASON_CATEGORY_LABELS: dict[ContestEventReasonCategory, str] = {
    ContestEventReasonCategory.TEST_CASES: "Test cases",
    ContestEventReasonCategory.VALIDATOR: "Validator",
    ContestEventReasonCategory.CHECKER_COMPARATOR: "Checker",
    ContestEventReasonCategory.LIMITS: "Limits",
    ContestEventReasonCategory.OTHER: "Other",
}


def visibility_allowed(kind: ContestEventKind, visibility: ContestEventVisibility) -> bool:
    """Return whether ``kind`` may be stored with ``visibility``.

    Args:
        kind: The event kind.
        visibility: The requested visibility.

    Returns:
        ``True`` when the policy admits that pairing.
    """
    return visibility in KIND_ALLOWED_VISIBILITY[kind]
