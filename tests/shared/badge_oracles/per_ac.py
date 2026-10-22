#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Oracle: the per-AC badges as ``arena_badges.per_ac_awards`` derived them at ``4d31f19a``.

Every event rescans its pair's whole history for the earlier submissions, which
is quadratic in a pair's history and is what #322 replaced.
"""

from __future__ import annotations

from datetime import datetime

import pytz

from shared.enumerations import ArenaBadge, Verdict
from shared.services.arena_badge_data import AcEvent, PairHistory, as_utc, timezone_name
from shared.services.arena_badge_writer import BadgeAwards

_NEVER_GIVE_UP_WA = 5
_NIGHT_START_HOUR = 0
_NIGHT_END_HOUR = 5  # exclusive
_WEEKEND_WEEKDAYS = (5, 6)  # Saturday, Sunday


def per_ac_awards(events: list[AcEvent], history: PairHistory) -> BadgeAwards:
    """Derive the per-submission badges for every event in chronological order."""
    awards: BadgeAwards = {}

    def grant(user_id: str, badge: ArenaBadge, submission_id: str) -> None:
        awards.setdefault((user_id, badge), submission_id)

    for event in events:
        tz = pytz.timezone(timezone_name(event))
        local = as_utc(event.created_at).astimezone(tz)
        grant(event.user_id, ArenaBadge.HELLO_WORLD, event.submission_id)
        if _NIGHT_START_HOUR <= local.hour < _NIGHT_END_HOUR:
            grant(event.user_id, ArenaBadge.NIGHT_WORKER, event.submission_id)
        if local.weekday() in _WEEKEND_WEEKDAYS:
            grant(event.user_id, ArenaBadge.WEEKEND_WORKER, event.submission_id)

        prior = _submissions_before(history.get((event.user_id, event.problem_id), []), event)
        if not prior:
            grant(event.user_id, ArenaBadge.ONE_SHOT, event.submission_id)
        if sum(1 for _, _, v in prior if v == Verdict.WA.value) >= _NEVER_GIVE_UP_WA:
            grant(event.user_id, ArenaBadge.NEVER_GIVE_UP, event.submission_id)
        if any(v in (Verdict.TLE.value, Verdict.MLE.value) for _, _, v in prior):
            grant(event.user_id, ArenaBadge.BIT_SCRUBBER, event.submission_id)
        if prior and prior[-1][2] == Verdict.RE.value:
            grant(event.user_id, ArenaBadge.BUG_KILLER, event.submission_id)
        if prior and prior[-1][2] == Verdict.PE.value:
            grant(event.user_id, ArenaBadge.TRIMMER, event.submission_id)
    return awards


def _submissions_before(
    pair_history: list[tuple[datetime, str, str | None]], event: AcEvent
) -> list[tuple[datetime, str, str | None]]:
    """Return the user's submissions for the problem strictly before this AC."""
    key = (as_utc(event.created_at), event.submission_id)
    return [row for row in pair_history if (as_utc(row[0]), row[1]) < key]
