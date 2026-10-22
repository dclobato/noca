#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Oracle: the STRIKE badges as ``arena_badge_rules.award_streaks`` derived them at ``4d31f19a``.

One query and one upsert per event user -- the N+1 that #322 replaced.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytz
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submissions as _submissions
from shared.db_schema.arena import arena_user_ratings as _ratings
from shared.enumerations import ArenaBadge
from shared.services.arena_badge_data import AcEvent, ac_join, as_utc, timezone_name
from shared.services.arena_badge_writer import BadgeAwards
from shared.services.arena_query_helpers import active_arena_judgment_subquery

_STRIKE_THRESHOLDS: tuple[tuple[int, ArenaBadge], ...] = (
    (3, ArenaBadge.STRIKE_3),
    (7, ArenaBadge.STRIKE_7),
    (30, ArenaBadge.STRIKE_30),
    (100, ArenaBadge.STRIKE_100),
    (365, ArenaBadge.STRIKE_365),
)


def consecutive_runs(days: list[date]) -> tuple[int, int]:
    """Return (run ending at the latest day, longest run anywhere) for sorted days."""
    if not days:
        return 0, 0
    longest = run = 1
    for prev, cur in zip(days, days[1:], strict=False):
        run = run + 1 if cur - prev == timedelta(days=1) else 1
        longest = max(longest, run)
    return run, longest


def streak_crossing_days(days: list[date], thresholds: tuple[int, ...]) -> dict[int, date]:
    """Return the first day on which a run reaches each threshold, for sorted days."""
    crossings: dict[int, date] = {}
    run = 0
    for index, day in enumerate(days):
        run = run + 1 if index and day - days[index - 1] == timedelta(days=1) else 1
        for threshold in thresholds:
            if run == threshold and threshold not in crossings:
                crossings[threshold] = day
    return crossings


async def award_streaks(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Recompute per-user solve streaks and derive the STRIKE badges they hold."""
    awards: BadgeAwards = {}
    by_user: dict[str, AcEvent] = {e.user_id: e for e in events}
    active = active_arena_judgment_subquery()
    for user_id, sample in by_user.items():
        tz = pytz.timezone(timezone_name(sample))
        rows = (
            await session.execute(
                select(_submissions.c.created_at, _submissions.c.id)
                .select_from(ac_join(active))
                .where(_submissions.c.user_id == user_id)
            )
        ).all()
        first_of_day: dict[date, tuple[datetime, str]] = {}
        for created_at, submission_id in rows:
            created = as_utc(created_at)
            day = created.astimezone(tz).date()
            if day not in first_of_day or (created, submission_id) < first_of_day[day]:
                first_of_day[day] = (created, submission_id)
        days = sorted(first_of_day)
        if not days:
            continue
        current, longest = consecutive_runs(days)
        is_sqlite = session.bind is not None and session.bind.dialect.name == "sqlite"
        insert = sqlite_insert if is_sqlite else pg_insert
        greatest = func.max if is_sqlite else func.greatest
        await session.execute(
            insert(_ratings)
            .values(user_id=user_id, current_streak=current, last_ac_date=days[-1], longest_streak=longest)
            .on_conflict_do_update(
                index_elements=["user_id"],
                set_={
                    "current_streak": current,
                    "last_ac_date": days[-1],
                    "longest_streak": greatest(_ratings.c.longest_streak, longest),
                },
            )
        )
        crossings = streak_crossing_days(days, tuple(threshold for threshold, _ in _STRIKE_THRESHOLDS))
        for threshold, badge in _STRIKE_THRESHOLDS:
            crossing_day = crossings.get(threshold)
            if longest < threshold or crossing_day is None:
                continue
            awards[(user_id, badge)] = first_of_day[crossing_day][1]
    return awards
