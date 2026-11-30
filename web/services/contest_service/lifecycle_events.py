#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest events of contest-level timing and settings changes (#391).

Callers lock the contest row (:func:`.locking.lock_contest_for_update`), take a
:func:`settings_snapshot`, apply their change, and then record the diff. An empty diff
writes nothing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind
from web.models import Contest, ContestEvent, UberAdmin, User
from web.services.contest_event_service import record_contest_event

#: Timing fields everyone sees (the end, the answer cutoff, the freeze).
PUBLIC_TIMING_FIELDS = ("duration_minutes", "stop_answers_after", "stop_updating_scoreboard")
#: Staff-facing timeouts.
TIMEOUT_FIELDS = ("clarifications_timeout_minutes", "tasks_timeout_minutes", "review_timeout_minutes")
#: Settings fields a settings change may show publicly.
PUBLIC_SETTING_FIELDS = (*PUBLIC_TIMING_FIELDS, "allow_print_requests", "release_problem_set_after_end")

Snapshot = dict[str, Any]


def settings_snapshot(contest: Contest) -> Snapshot:
    """Return the tracked settings of ``contest``.

    Args:
        contest: The contest, read under its row lock.

    Returns:
        Field name to value, for every public setting and timeout.
    """
    return {field: getattr(contest, field) for field in (*PUBLIC_SETTING_FIELDS, *TIMEOUT_FIELDS)}


def _diff(before: Snapshot, after: Snapshot, fields: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    return {field: {"old": before[field], "new": after[field]} for field in fields if before[field] != after[field]}


async def record_started_early(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, old_start: datetime
) -> ContestEvent | None:
    """Record ``CONTEST_STARTED_EARLY`` at contest time 0.

    Args:
        session: The request session.
        contest: The contest, already holding its new start time.
        actor: The admin who started it.
        old_start: The scheduled start it replaced.

    Returns:
        The event.
    """
    return await record_contest_event(
        session,
        contest,
        ContestEventKind.CONTEST_STARTED_EARLY,
        actor=actor,
        public={"old_start_time": old_start.isoformat(), "new_start_time": contest.start_time.isoformat()},
        now=contest.start_time,
    )


async def record_ended_early(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, before: Snapshot
) -> ContestEvent | None:
    """Record ``CONTEST_ENDED_EARLY`` with every timing field the early end changed.

    Args:
        session: The request session.
        contest: The contest after the early end was applied.
        actor: The admin who ended it.
        before: :func:`settings_snapshot` taken under the lock before the change.

    Returns:
        The event, or ``None`` when nothing changed (a repeat within the same minute).
    """
    after = settings_snapshot(contest)
    public = _diff(before, after, PUBLIC_TIMING_FIELDS)
    staff = _diff(before, after, TIMEOUT_FIELDS)
    if not public and not staff:
        return None
    return await record_contest_event(
        session,
        contest,
        ContestEventKind.CONTEST_ENDED_EARLY,
        actor=actor,
        public={"changes": public},
        staff={"changes": staff},
    )


async def record_settings_changed(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    before: Snapshot,
    *,
    old_sites: list[str],
    new_sites: list[str],
) -> ContestEvent | None:
    """Record ``CONTEST_SETTINGS_CHANGED``: public when a public field changed, else staff.

    Args:
        session: The request session.
        contest: The contest after the update was applied.
        actor: The admin who saved the form.
        before: :func:`settings_snapshot` taken under the lock before the change.
        old_sites: Site names before the save.
        new_sites: Site names after the save.

    Returns:
        The event, or ``None`` when nothing changed or the contest has not started.
    """
    after = settings_snapshot(contest)
    public = _diff(before, after, PUBLIC_SETTING_FIELDS)
    timeouts = _diff(before, after, TIMEOUT_FIELDS)
    sites = {"old": old_sites, "new": new_sites} if sorted(old_sites) != sorted(new_sites) else None
    if not public and not timeouts and sites is None:
        return None
    return await record_contest_event(
        session,
        contest,
        ContestEventKind.CONTEST_SETTINGS_CHANGED,
        actor=actor,
        public={"changes": public},
        staff={"changes": timeouts, "sites": sites},
    )


async def record_release(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, kind: ContestEventKind
) -> ContestEvent | None:
    """Record a scoreboard or problem-set release or withdrawal.

    Args:
        session: The request session.
        contest: The contest.
        actor: The admin who released or withdrew.
        kind: ``SCOREBOARD_RELEASED``, ``PROBLEM_SET_RELEASED`` or ``PROBLEM_SET_WITHDRAWN``.

    Returns:
        The event, or ``None`` before the start (withdrawing an armed release).
    """
    return await record_contest_event(session, contest, kind, actor=actor)
