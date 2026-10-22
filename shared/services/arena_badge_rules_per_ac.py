#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-submission Arena badges, derived in one linear walk (#322).

HELLO_WORLD, NIGHT_WORKER, WEEKEND_WORKER, ONE_SHOT, NEVER_GIVE_UP, BIT_SCRUBBER,
BUG_KILLER and TRIMMER each look at one Accepted submission and at the earlier
submissions on its problem. :func:`per_ac_awards` feeds both, in canonical
``(created_at, id)`` order, to a :class:`PerAcAccumulator` that keeps four
scalars per ``(user, problem)``, so a pair's history is read once however many
ACs it holds. Both passes use it: the incremental pass over its batch, the full
pass over each batch of users.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

import pytz

from shared.enumerations import ArenaBadge, Verdict
from shared.services.arena_badge_data import AcEvent, PairHistory, as_utc, timezone_name
from shared.services.arena_badge_writer import BadgeAwards

__all__ = ["PerAcAccumulator", "per_ac_awards"]

_NEVER_GIVE_UP_WA = 5
_NIGHT_START_HOUR = 0
_NIGHT_END_HOUR = 5  # exclusive
_WEEKEND_WEEKDAYS = (5, 6)  # Saturday, Sunday


def per_ac_awards(events: list[AcEvent], history: PairHistory) -> BadgeAwards:
    """Derive the per-submission badges for every event in chronological order.

    Events arrive in chronological order, so the first grant of a badge is the
    earliest qualifying AC -- which is the submission the badge is anchored to.
    Every event is walked, holder or not: on a full pass the result is the
    complete desired state for these badges, and a user skipped because they
    already hold one would read as no longer earning it.

    The history and the events are merged into one canonical ``(created_at, id)``
    stream and fed to a :class:`PerAcAccumulator`, so each history row is read
    once rather than once per later AC on its problem (#322). An event is fed
    before a history row with the same key: the earlier submissions are strictly
    earlier, and an AC is never its own predecessor.
    """
    stream: list[tuple[tuple[datetime, str], int, AcEvent | tuple[str, str, str | None]]] = [
        ((as_utc(event.created_at), event.submission_id), 0, event) for event in events
    ]
    stream.extend(
        ((as_utc(created_at), submission_id), 1, (user_id, problem_id, verdict))
        for (user_id, problem_id), rows in history.items()
        for created_at, submission_id, verdict in rows
    )
    stream.sort(key=lambda item: item[:2])
    accumulator = PerAcAccumulator()
    for _, _, item in stream:
        if isinstance(item, AcEvent):
            accumulator.event(item)
        else:
            accumulator.submission(*item)
    return accumulator.awards


@dataclass
class _PriorSubmissions:
    """What the per-AC rules need to know about a pair's earlier submissions."""

    count: int = 0
    wrong_answers: int = 0
    slow: bool = False
    last_verdict: str | None = None


class PerAcAccumulator:
    """Per-AC badges from one stream of submissions in canonical order.

    Feed every submission of the evaluated pairs with :meth:`submission` and every
    Accepted event with :meth:`event`, in ``(created_at, id)`` order, an event
    before the submission row it is. The state per ``(user, problem)`` is four
    scalars, whatever the length of the history: the number of earlier
    submissions, their WA count, whether one was TLE or MLE, and the last verdict.
    """

    def __init__(self) -> None:
        """Start with no pairs seen and no badges granted."""
        self.awards: BadgeAwards = {}
        self._prior: dict[tuple[str, str], _PriorSubmissions] = defaultdict(_PriorSubmissions)

    def submission(self, user_id: str, problem_id: str, verdict: str | None) -> None:
        """Record one submission of the pair as earlier than every later event."""
        prior = self._prior[(user_id, problem_id)]
        prior.count += 1
        prior.wrong_answers += verdict == Verdict.WA.value
        prior.slow = prior.slow or verdict in (Verdict.TLE.value, Verdict.MLE.value)
        prior.last_verdict = verdict

    def event(self, event: AcEvent) -> None:
        """Grant what this AC earns given the pair's submissions fed so far."""
        tz = pytz.timezone(timezone_name(event))
        local = as_utc(event.created_at).astimezone(tz)
        self._grant(event, ArenaBadge.HELLO_WORLD)
        if _NIGHT_START_HOUR <= local.hour < _NIGHT_END_HOUR:
            self._grant(event, ArenaBadge.NIGHT_WORKER)
        if local.weekday() in _WEEKEND_WEEKDAYS:
            self._grant(event, ArenaBadge.WEEKEND_WORKER)

        prior = self._prior.get((event.user_id, event.problem_id), _PriorSubmissions())
        if not prior.count:
            self._grant(event, ArenaBadge.ONE_SHOT)
        if prior.wrong_answers >= _NEVER_GIVE_UP_WA:
            self._grant(event, ArenaBadge.NEVER_GIVE_UP)
        if prior.slow:
            self._grant(event, ArenaBadge.BIT_SCRUBBER)
        if prior.last_verdict == Verdict.RE.value:
            self._grant(event, ArenaBadge.BUG_KILLER)
        if prior.last_verdict == Verdict.PE.value:
            self._grant(event, ArenaBadge.TRIMMER)

    def _grant(self, event: AcEvent, badge: ArenaBadge) -> None:
        """Anchor ``badge`` to this event unless an earlier one already earned it."""
        self.awards.setdefault((event.user_id, badge), event.submission_id)
