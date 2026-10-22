#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Sequence and burst Arena badge rules.

Both badges here are earned by a run of submissions rather than by one, so each
is anchored to the submission that closed the run: the AC that made the streak
15 problems long, and the third non-Accepted verdict inside the 90-second window.

Both return the badges they derive rather than writing them. On a full pass the
walk covers all history, so the run that closed *first* is the one named, which
is what makes the anchor stable across passes.
"""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Row, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submission_judgments as _judgments
from shared.db_schema.arena import arena_submissions as _submissions
from shared.enumerations import ArenaBadge, JudgmentStatus, Verdict
from shared.services.arena_badge_data import AcEvent, NonAcEvent, as_utc, chunked, user_submissions
from shared.services.arena_badge_writer import BadgeAwards

__all__ = ["LocoCoderRule", "ThisIsTheWayRule", "award_this_is_the_way", "lococoder_awards"]
from shared.services.arena_query_helpers import active_arena_judgment_subquery

_THIS_IS_THE_WAY_RUN = 15
_LOCOCODER_COUNT = 3
_LOCOCODER_WINDOW_SECONDS = 90


async def award_this_is_the_way(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Derive THIS_IS_THE_WAY for a 15-AC run over distinct problems.

    Anchored to the 15th AC of the run -- the submission that completed it.
    """
    user_ids = sorted({e.user_id for e in events})
    if not user_ids:
        return {}

    rows: list[Row[Any]] = []
    for chunk in chunked(user_ids):  # a user's rows all fall in one chunk (#322)
        active = active_arena_judgment_subquery(user_submissions(chunk))
        rows += (
            await session.execute(
                select(
                    _submissions.c.user_id,
                    _submissions.c.problem_id,
                    _submissions.c.id,
                    _submissions.c.created_at,
                    _judgments.c.final_verdict,
                )
                .select_from(
                    _submissions.join(active, active.c.submission_id == _submissions.c.id).join(
                        _judgments,
                        and_(
                            _judgments.c.submission_id == _submissions.c.id,
                            _judgments.c.created_at == active.c.max_created_at,
                        ),
                    )
                )
                .where(
                    _submissions.c.user_id.in_(chunk),
                    _judgments.c.status == JudgmentStatus.DONE.value,
                    _judgments.c.final_verdict.isnot(None),
                )
                .order_by(_submissions.c.user_id, _submissions.c.created_at, _submissions.c.id, _judgments.c.id)
            )
        ).all()

    rules: dict[str, ThisIsTheWayRule] = defaultdict(ThisIsTheWayRule)
    for row in rows:
        rules[row.user_id].feed(row.problem_id, row.final_verdict, row.id)
    return {(user_id, ArenaBadge.THIS_IS_THE_WAY): rule.anchor for user_id, rule in rules.items() if rule.anchor}


class ThisIsTheWayRule:
    """THIS_IS_THE_WAY for one user, fed their DONE verdict rows in canonical order.

    A run is consecutive Accepted rows on distinct problems; any other verdict ends
    it, and an AC on a problem already in the run restarts it there. Rows of one
    submission with tied judgments come in judgment-id order (#322, D1), the one
    order every read agrees on.
    """

    def __init__(self) -> None:
        """Start with an empty run."""
        self._run: set[str] = set()
        self.anchor: str | None = None

    def feed(self, problem_id: str, verdict: str | None, submission_id: str) -> None:
        """Extend, restart or end the run, anchoring the AC that makes it 15 long."""
        if self.anchor is not None:
            return
        if verdict != Verdict.AC.value:
            self._run.clear()
        elif problem_id in self._run:
            self._run = {problem_id}
        else:
            self._run.add(problem_id)
        if len(self._run) >= _THIS_IS_THE_WAY_RUN:
            self.anchor = submission_id
            self._run.clear()


class LocoCoderRule:
    """LOCO_CODER for one user, fed their non-AC events.

    Per problem, the events in ``(created_at, id)`` order fill a 90-second window;
    the third one inside it closes the window and is the candidate anchor, and
    the problem is done. The user's anchor is the earliest candidate. A window
    never holds more than three events before it closes.
    """

    def __init__(self) -> None:
        """Start with no events."""
        self._recent: dict[str, deque[NonAcEvent]] = defaultdict(deque)
        self._closed: set[str] = set()
        self._earliest: tuple[datetime, str] | None = None

    def feed(self, event: NonAcEvent) -> None:
        """Take the next non-AC event of its problem."""
        if event.problem_id in self._closed:
            return
        recent = self._recent[event.problem_id]
        recent.append(event)
        window = timedelta(seconds=_LOCOCODER_WINDOW_SECONDS)
        while as_utc(event.created_at) - as_utc(recent[0].created_at) > window:
            recent.popleft()
        if len(recent) >= _LOCOCODER_COUNT:
            key = (as_utc(event.created_at), event.submission_id)
            if self._earliest is None or key < self._earliest:
                self._earliest = key
            self._closed.add(event.problem_id)
            del self._recent[event.problem_id]

    @property
    def anchor(self) -> str | None:
        """Return the earliest submission that closed a window, if any."""
        return self._earliest[1] if self._earliest else None


def lococoder_awards(events: list[NonAcEvent]) -> BadgeAwards:
    """Derive LOCO_CODER for 3 non-AC verdicts on one problem within 90 seconds.

    Anchored to the third submission in the window -- the one that closed it.
    Unlike every other badge, that submission is not Accepted, which is exactly
    what the badge records. A user who closed a window on several problems is
    anchored to the earliest such submission.
    """
    rules: dict[str, LocoCoderRule] = defaultdict(LocoCoderRule)
    for event in sorted(events, key=lambda e: (as_utc(e.created_at), e.submission_id)):
        rules[event.user_id].feed(event)
    return {(user_id, ArenaBadge.LOCO_CODER): rule.anchor for user_id, rule in rules.items() if rule.anchor}
