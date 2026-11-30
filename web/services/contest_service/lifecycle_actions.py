#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest lifecycle changes decided on the locked contest row (#391).

Starting a contest now and publishing or withdrawing the final scoreboard and the
problem set each lock the contest row, re-check their guard on what is committed, then
change the flag and record the contest event in the caller's transaction. A
concurrent second request therefore sees the first one's commit and reports that
nothing changed, without writing a second event. The routes keep their messages and
audit trail; the caller commits.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind
from web.models import Contest, UberAdmin, User

from .authorization import ensure_contest_has_sites
from .lifecycle_events import record_release, record_started_early
from .locking import lock_contest_for_update

ReleaseOutcome = Literal["not_ended", "unchanged", "changed"]


async def start_contest_now(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, *, now: datetime | None = None
) -> bool:
    """Move the start of an upcoming contest to now and record ``CONTEST_STARTED_EARLY``.

    Args:
        session: The request session; the caller commits.
        contest: The contest.
        actor: The admin starting it.
        now: The new start time; defaults to the current UTC time.

    Returns:
        ``True`` when the contest was started, ``False`` when the locked row shows it
        already started.

    Raises:
        ValueError: When the contest has no site yet.
    """
    await lock_contest_for_update(session, contest)
    if not contest.upcoming:
        return False
    await ensure_contest_has_sites(session, contest)
    old_start = contest.start_time
    contest.start_time = now or datetime.now(UTC)
    await record_started_early(session, contest, actor, old_start)
    return True


async def release_final_scoreboard(session: AsyncSession, contest: Contest, actor: User | UberAdmin) -> ReleaseOutcome:
    """Release the final scoreboard of an ended contest once.

    Args:
        session: The request session; the caller commits.
        contest: The contest.
        actor: The admin releasing it.

    Returns:
        ``"not_ended"``, ``"unchanged"`` (already released) or ``"changed"``.
    """
    await lock_contest_for_update(session, contest)
    if not contest.is_past:
        return "not_ended"
    if contest.release_scoreboard_after_end:
        return "unchanged"
    contest.release_scoreboard_after_end = True
    await record_release(session, contest, actor, ContestEventKind.SCOREBOARD_RELEASED)
    return "changed"


async def set_problem_set_release(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, *, release: bool
) -> ReleaseOutcome:
    """Publish (ended contests only) or withdraw (any time) the public problem set.

    Args:
        session: The request session; the caller commits.
        contest: The contest.
        actor: The admin.
        release: ``True`` to publish, ``False`` to withdraw.

    Returns:
        ``"not_ended"`` (publishing before the end), ``"unchanged"`` or ``"changed"``.
        A withdrawal before the start changes the flag but writes no event.
    """
    await lock_contest_for_update(session, contest)
    if release and not contest.is_past:
        return "not_ended"
    if contest.release_problem_set_after_end == release:
        return "unchanged"
    contest.release_problem_set_after_end = release
    kind = ContestEventKind.PROBLEM_SET_RELEASED if release else ContestEventKind.PROBLEM_SET_WITHDRAWN
    await record_release(session, contest, actor, kind)
    return "changed"
