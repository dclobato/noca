#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The staff "Contest events" report: page rows and the PDF job (#391).

Only callers behind a contest-staff role check build these rows: they include
staff-only events, teams and staff reasons. Times use the contest-records format
(``hh:mm:ss`` plus minutes), and actors use the labels snapshotted when each event
happened.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import (
    KIND_LABELS,
    REASON_CATEGORY_LABELS,
    ContestEventKind,
    ContestEventReasonCategory,
)
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from shared.services.scoreboard_projection import ordinal_to_label
from web.models import Contest, ContestEvent, Problem, User
from web.version import APP_VERSION

from .reader import list_staff_events
from .writer import actor_label

#: Bump when the PDF layout of this report changes (its cache key).
LAYOUT_VERSION = "1"


@dataclass(frozen=True, slots=True)
class EventRow:
    """One report row, already formatted for the page and the PDF."""

    id: str
    time: str
    minutes: int
    kind: str
    kind_label: str
    actor: str
    problem: str | None
    team: str | None
    category: str | None
    reason: str | None
    summary: str
    staff_only: bool
    caused_by_id: str | None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable copy for the PDF job."""
        return {field: getattr(self, field) for field in self.__slots__}


def format_contest_time(seconds: int) -> str:
    """Format a contest-relative offset as ``hh:mm:ss`` without wrapping at a day.

    Args:
        seconds: Seconds since the contest start.

    Returns:
        The formatted time.
    """
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _changes(changes: dict[str, Any]) -> str:
    return ", ".join(f"{field}: {change['old']} → {change['new']}" for field, change in changes.items())


def _override_change(change: dict[str, Any]) -> str:
    """Describe a per-language override change with its values."""
    old, new = change.get("old") or {}, change.get("new") or {}
    if change.get("change") == "removed":
        return "removed"
    if change.get("change") == "added":
        return "added (" + ", ".join(f"{field}: {value}" for field, value in new.items() if value is not None) + ")"
    diffs = [f"{field}: {old.get(field)} → {value}" for field, value in new.items() if old.get(field) != value]
    return "changed (" + ", ".join(diffs) + ")"


def safe_summary(kind: ContestEventKind, payload: Any) -> str:
    """Summarize a stored payload, or return an empty summary when it is malformed.

    Args:
        kind: The event kind.
        payload: The stored payload, possibly not the expected objects.

    Returns:
        The summary, or ``""`` when the stored JSON cannot be read.
    """
    if not isinstance(payload, dict):
        return ""
    try:
        return summarize(kind, payload)
    except AttributeError, KeyError, TypeError:
        return ""


def summarize(kind: ContestEventKind, payload: dict[str, Any]) -> str:
    """Build the one-line, human-readable summary of an event's payload.

    Args:
        kind: The event kind.
        payload: The stored ``{"public", "staff"}`` payload.

    Returns:
        The summary, possibly empty.
    """
    public, staff = payload.get("public") or {}, payload.get("staff") or {}
    match kind:
        case ContestEventKind.REJUDGE:
            verdict = staff.get("from_verdict") or staff.get("from_status") or "?"
            return f"{'Recovery' if staff.get('recovery') else 'Rejudge'} of a judgment that was {verdict}"
        case ContestEventKind.REJUDGE_LIMIT_BATCH:
            return f"{public.get('queued_count', 0)} judgment(s) queued, language {public.get('language', 'all')}"
        case ContestEventKind.REJUDGE_RECOVERY_BATCH:
            letters = ", ".join(problem["letter"] for problem in public.get("problems", []))
            return f"{public.get('recovered_count', 0)} recovered, {staff.get('skipped_count', 0)} skipped ({letters})"
        case ContestEventKind.VERDICT_OVERRIDE | ContestEventKind.OVERRIDE_SUPERSEDED:
            return f"{staff.get('original_verdict')} → {staff.get('new_verdict')}"
        case (
            ContestEventKind.BALLOON_TASK_REMOVED
            | ContestEventKind.BALLOON_REVOKED
            | ContestEventKind.BALLOON_TASK_ADJUSTED
        ):
            task = staff.get("task") or {}
            balloon = task.get("balloon_type") or task.get("task_type")
            label = {"FIRST_BALLOON": "first-solve balloon (star)", "BALLOON": "regular balloon"}.get(balloon or "")
            if label is None:
                return ""
            if kind == ContestEventKind.BALLOON_REVOKED:
                return f"Retrieve {label}"
            if kind == ContestEventKind.BALLOON_TASK_ADJUSTED:
                return f"Delivery {staff.get('action')}: {label}"
            return f"Removed delivery: {label}"
        case ContestEventKind.USER_ADDED | ContestEventKind.USER_UPDATED:
            subject = staff.get("subject") or {}
            parts = [f"{subject.get('fullname')} ({subject.get('username')}, {subject.get('role')})"]
            if staff.get("changes"):
                parts.append(_changes(staff["changes"]))
            if staff.get("credentials_changed"):
                parts.append("changed: " + ", ".join(staff["credentials_changed"]))
            if staff.get("chief_judge"):
                parts.append(f"chief judge: {staff['chief_judge']['old']} → {staff['chief_judge']['new']}")
            return "; ".join(parts)
        case ContestEventKind.CHIEF_JUDGE_CHANGED:
            return f"{staff.get('old') or 'none'} → {staff.get('new') or 'none'}"
        case ContestEventKind.CONTEST_STARTED_EARLY:
            return f"start {public.get('old_start_time')} → {public.get('new_start_time')}"
        case ContestEventKind.CONTEST_ENDED_EARLY | ContestEventKind.CONTEST_SETTINGS_CHANGED:
            parts = [text for text in (_changes(public.get("changes", {})), _changes(staff.get("changes", {}))) if text]
            if staff.get("sites"):
                parts.append(f"sites: {', '.join(staff['sites']['old'])} → {', '.join(staff['sites']['new'])}")
            return "; ".join(parts)
        case ContestEventKind.LIMITS_CHANGED:
            parts = []
            if public.get("fallback"):
                parts.append("fallback " + _changes(public["fallback"]))
            for language, change in (public.get("overrides") or {}).items():
                parts.append(f"{language} override {_override_change(change)}")
            parts.append("submissions affected" if public.get("affected") else "no submission affected")
            return "; ".join(parts)
        case _:
            return ""


async def build_event_rows(
    session: AsyncSession,
    contest: Contest,
    *,
    kinds: Collection[ContestEventKind] | None = None,
    problem_id: str | None = None,
) -> list[EventRow]:
    """Return the staff report rows of the contest, filtered by kind and problem.

    Args:
        session: Database session.
        contest: The contest.
        kinds: Restrict to these kinds.
        problem_id: Restrict to events concerning this problem.

    Returns:
        Rows in contest-time order.
    """
    events = await list_staff_events(session, contest, kinds=kinds, problem_id=problem_id)
    problems = {
        problem.id: problem
        for problem in (await session.scalars(select(Problem).where(Problem.contest_id == contest.id))).all()
    }
    team_ids = {event.team_id for event in events if event.team_id}
    teams: dict[str, User] = {}
    if team_ids:
        teams = {user.id: user for user in (await session.scalars(select(User).where(User.id.in_(team_ids)))).all()}
    return [_row(event, problems, teams) for event in events]


def _row(event: ContestEvent, problems: dict[str, Problem], teams: dict[str, User]) -> EventRow:
    kind = ContestEventKind(event.kind)
    problem = problems.get(event.problem_id) if event.problem_id else None
    team = teams.get(event.team_id) if event.team_id else None
    category = ContestEventReasonCategory(event.reason_category) if event.reason_category else None
    return EventRow(
        id=event.id,
        time=format_contest_time(event.timestamp_seconds),
        minutes=event.timestamp_seconds // 60,
        kind=kind.value,
        kind_label=KIND_LABELS[kind],
        actor=event.actor_label,
        problem=f"{ordinal_to_label(problem.ordinal)} — {problem.title}" if problem is not None else None,
        team=actor_label(team) if team is not None else None,
        category=REASON_CATEGORY_LABELS[category] if category is not None else None,
        reason=event.reason,
        summary=safe_summary(kind, event.payload),
        staff_only=event.visibility == "staff",
        caused_by_id=event.caused_by_event_id,
    )


def build_contest_events_spec(
    contest: Contest,
    rows: list[EventRow],
    *,
    filter_label: str,
    brand_name: str,
) -> RenderJobSpec:
    """Return the content-addressed print job of the report.

    Args:
        contest: The contest.
        rows: The rows already filtered for the page.
        filter_label: Human-readable description of the active filters.
        brand_name: Public brand used in the footer.

    Returns:
        The render job.
    """
    return RenderJobSpec(
        RenderTemplate.CONTEST_EVENTS,
        fields={
            "title": f"{contest.contest_name} — Contest events",
            "filters": filter_label,
            "layout_version": LAYOUT_VERSION,
        },
        data={"rows": [row.as_dict() for row in rows]},
        footer_credit=f"Powered by {brand_name} v{APP_VERSION}",
        number_pages=True,
    )
