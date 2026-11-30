#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Display history, active problem columns, and durable rejudge revisions."""

from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import (
    REASON_CATEGORY_LABELS,
    REJUDGE_COMPLETION_KINDS,
    REJUDGE_KINDS,
    ContestEventReasonCategory,
    ContestEventVisibility,
)
from shared.db_schema import contest_events, contests, judging_fixes, pending_rejudges, problems

from .contest_public_events import load_public_contest_events
from .scoreboard_projection import ordinal_to_label

REJUDGE_BOARD_KINDS = REJUDGE_KINDS | REJUDGE_COMPLETION_KINDS


@dataclass(frozen=True, slots=True)
class RejudgeUpdate:
    """One public judging update, formatted consistently across boards."""

    id: str
    status: str
    problems: str
    time: str
    reason: str
    actor: str


async def load_rejudge_updates(
    session: AsyncSession, contest_id: str, *, hide_completed_starts: bool = False
) -> list[RejudgeUpdate]:
    """Load public rejudge updates newest first, optionally omitting settled starts."""
    events = await load_public_contest_events(session, contest_id, kinds=REJUDGE_BOARD_KINDS)
    settled_starts: set[str] = set()
    if hide_completed_starts:
        settled_starts = {event.rejudge_start_id for event in events if event.rejudge_start_id is not None}
        if settled_starts:
            # A recovery batch emits a completion for each problem. Its start stays
            # visible until the last pending problem is settled.
            pending = select(judging_fixes.c.event_id).union_all(select(pending_rejudges.c.event_id)).subquery()
            pending_starts = await session.scalars(
                select(pending.c.event_id)
                .join(contest_events, contest_events.c.id == pending.c.event_id)
                .where(contest_events.c.contest_id == contest_id)
            )
            settled_starts.difference_update(pending_starts)

    updates = []
    for event in reversed(events):
        if event.id in settled_starts:
            continue
        problems_text = ", ".join(
            [f"{event.problem_letter} · {event.problem_title}"]
            if event.problem_letter
            else [f"{problem['letter']} · {problem['title']}" for problem in event.public.get("problems", ())]
        )
        minutes, seconds = divmod(event.timestamp_seconds, 60)
        category = REASON_CATEGORY_LABELS[event.reason_category or ContestEventReasonCategory.OTHER]
        reason = f"{category} · {event.reason}" if event.reason else category
        updates.append(
            RejudgeUpdate(
                id=event.id,
                status="Completed" if event.kind in REJUDGE_COMPLETION_KINDS else "Started",
                problems=problems_text,
                time=f"{minutes}:{seconds:02d}",
                reason=reason,
                actor=event.actor_label or "System",
            )
        )
    return updates


async def load_rejudging_labels(session: AsyncSession, contest_id: str) -> set[str]:
    """Return labels for problem columns with any outstanding rejudge work."""
    pending = select(judging_fixes.c.problem_id).union(select(pending_rejudges.c.problem_id)).subquery()
    ordinals = await session.scalars(
        select(problems.c.ordinal)
        .join(pending, pending.c.problem_id == problems.c.id)
        .where(problems.c.contest_id == contest_id)
    )
    return {ordinal_to_label(ordinal) for ordinal in ordinals}


async def load_rejudge_revisions(
    session: AsyncSession,
    contest_ids: Collection[str] | None,
    *,
    completions_only: bool = False,
    started_only: bool = False,
) -> dict[str, int]:
    """Count append-only events as durable, monotone contest revisions.

    Detached stream subscriptions use the current database clock and contest
    start time so an early start applies to already-open connections.
    """
    if contest_ids is not None and not contest_ids:
        return {}
    kinds = REJUDGE_COMPLETION_KINDS if completions_only else REJUDGE_BOARD_KINDS
    contest = contest_events.c.contest_id
    query = (
        select(contest, func.count())
        .where(contest_events.c.kind.in_(kinds), contest_events.c.visibility == ContestEventVisibility.PUBLIC)
        .group_by(contest)
    )
    if started_only:
        query = query.join(contests, contests.c.id == contest).where(
            contests.c.animator_enabled.is_(True), contests.c.start_time <= func.now()
        )
    if contest_ids is not None:
        query = query.where(contest.in_(contest_ids))
    return dict((await session.execute(query)).tuples().all())
