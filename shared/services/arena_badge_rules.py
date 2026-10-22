#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Aggregate badge rules: streaks and FULL_CLEAR.

These rules need per-problem or per-user aggregates rather than a single
submission's history, so they live apart from the per-submission evaluator in
``arena_badges``. Data access helpers come from ``arena_badge_data``. The
dynamic ROCK_CRACKER rule lives in ``arena_badge_rules_rock_cracker``, and on a full
pass FULL_CLEAR and the other population badges are derived in SQL by
``arena_badge_population``.

An aggregate badge is earned by a *set* of submissions crossing a threshold, so
"the submission that awarded it" is a convention rather than a fact. The
convention here is the submission that crossed the threshold -- the AC that
completed the streak, that reached the Nth distinct problem, that finished the
set -- and each rule below identifies it explicitly rather than picking any
member of the qualifying set.

Every rule returns the badges it derives as a :data:`BadgeAwards` mapping and
writes nothing. A threshold reached with no derivable anchor yields no badge:
the ledger has no row that names nothing, so "awarded without provenance" is not
a state these rules can produce.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from datetime import date, datetime, timedelta

import pytz
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_problem_set_problems, arena_problem_sets, arena_problem_solvers
from shared.db_schema.arena import arena_submissions as _submissions
from shared.db_schema.arena import arena_user_ratings as _ratings
from shared.enumerations import ArenaBadge
from shared.services.arena_badge_data import (
    AcEvent,
    ac_join,
    as_utc,
    load_first_ac_submissions,
    timezone_name,
    user_submissions,
)
from shared.services.arena_badge_writer import BadgeAwards
from shared.services.arena_query_helpers import active_arena_judgment_subquery, active_class_members_subquery

_STRIKE_THRESHOLDS: tuple[tuple[int, ArenaBadge], ...] = (
    (3, ArenaBadge.STRIKE_3),
    (7, ArenaBadge.STRIKE_7),
    (30, ArenaBadge.STRIKE_30),
    (100, ArenaBadge.STRIKE_100),
    (365, ArenaBadge.STRIKE_365),
)
# Users per streak query and upsert: one bind parameter each in the query, and six
# per row in the upsert (four streak values plus two column defaults), so a chunk of
# 6,000 parameters stays far below asyncpg's 32,767.
_STREAK_USER_CHUNK = 1000


def consecutive_runs(days: list[date]) -> tuple[int, int]:
    """Return (run ending at the latest day, longest run anywhere) for sorted days.

    Args:
        days: Sorted, distinct solve-days.

    Returns:
        Tuple of the run length ending at the last day and the maximum run length.
    """
    if not days:
        return 0, 0
    longest = run = 1
    for prev, cur in zip(days, days[1:], strict=False):
        run = run + 1 if cur - prev == timedelta(days=1) else 1
        longest = max(longest, run)
    return run, longest


def streak_crossing_days(days: list[date], thresholds: tuple[int, ...]) -> dict[int, date]:
    """Return the first day on which a run reaches each threshold, for sorted days.

    A STRIKE badge is earned by the longest run anywhere in the user's history,
    so its anchor is the day that run first reached the threshold -- not the
    user's latest solve, which may belong to an unrelated, shorter run.

    Args:
        days: Sorted, distinct solve-days.
        thresholds: Run lengths to locate.

    Returns:
        Threshold to the earliest day a run of that length ended on. A threshold
        no run ever reached is absent.
    """
    crossings: dict[int, date] = {}
    run = 0
    for index, day in enumerate(days):
        run = run + 1 if index and day - days[index - 1] == timedelta(days=1) else 1
        for threshold in thresholds:
            if run == threshold and threshold not in crossings:
                crossings[threshold] = day
    return crossings


class StreakRule:
    """The solve-day streaks of one user, fed their Accepted rows one at a time.

    The state is the earliest ``(created_at, id)`` AC of each local solve-day;
    ``ac_join`` may repeat a submission with tied judgments, and keeping the
    minimum per day makes that harmless. Each STRIKE badge is anchored to the
    user's earliest AC on the day their longest run first reached that length:
    the submission that completed the streak.
    """

    def __init__(self, timezone: str) -> None:
        """Start with no solve-days, reading days in ``timezone``."""
        self._zone = pytz.timezone(timezone)
        self._first_of_day: dict[date, tuple[datetime, str]] = {}

    def feed(self, created_at: datetime, submission_id: str) -> None:
        """Take one Accepted row."""
        created = as_utc(created_at)
        day = created.astimezone(self._zone).date()
        if day not in self._first_of_day or (created, submission_id) < self._first_of_day[day]:
            self._first_of_day[day] = (created, submission_id)

    def result(self, user_id: str) -> tuple[dict[str, object] | None, BadgeAwards]:
        """Return the user's streak columns (``None`` without a solve-day) and STRIKE badges."""
        days = sorted(self._first_of_day)
        if not days:
            return None, {}
        current, longest = consecutive_runs(days)
        row: dict[str, object] = {
            "user_id": user_id,
            "current_streak": current,
            "last_ac_date": days[-1],
            "longest_streak": longest,
        }
        crossings = streak_crossing_days(days, tuple(threshold for threshold, _ in _STRIKE_THRESHOLDS))
        awards: BadgeAwards = {}
        for threshold, badge in _STRIKE_THRESHOLDS:
            crossing_day = crossings.get(threshold)
            if longest < threshold or crossing_day is None:
                continue
            awards[(user_id, badge)] = self._first_of_day[crossing_day][1]
        return row, awards


async def award_streaks(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Recompute per-user solve streaks and derive the STRIKE badges they hold.

    The ``arena_user_ratings`` streak columns are upserted as a side effect, since
    the same per-day walk produces both (:class:`StreakRule`).

    The ACs of all event users come from one query per chunk of users, and the
    streak columns go back in one multi-row upsert per chunk, rather than a query
    and an upsert per user (#322). A user's days are read in their own timezone,
    taken from their last event.
    """
    awards: BadgeAwards = {}
    by_user: dict[str, AcEvent] = {e.user_id: e for e in events}
    user_ids = sorted(by_user)
    for start in range(0, len(user_ids), _STREAK_USER_CHUNK):
        chunk = user_ids[start : start + _STREAK_USER_CHUNK]
        rules = {user_id: StreakRule(timezone_name(by_user[user_id])) for user_id in chunk}
        active = active_arena_judgment_subquery(user_submissions(chunk))
        for user_id, created_at, submission_id in (
            await session.execute(
                select(_submissions.c.user_id, _submissions.c.created_at, _submissions.c.id)
                .select_from(ac_join(active))
                .where(_submissions.c.user_id.in_(chunk))
            )
        ).all():
            rules[user_id].feed(created_at, submission_id)
        streak_rows: list[dict[str, object]] = []
        for user_id in chunk:
            row, user_awards = rules[user_id].result(user_id)
            if row is not None:
                streak_rows.append(row)
            awards |= user_awards
        await upsert_streaks(session, streak_rows)
    return awards


async def upsert_streaks(session: AsyncSession, rows: list[dict[str, object]]) -> None:
    """Write the streak columns of ``rows``, never lowering ``longest_streak``.

    One multi-row upsert per chunk of :data:`_STREAK_USER_CHUNK` users.
    """
    is_sqlite = session.bind is not None and session.bind.dialect.name == "sqlite"
    insert = sqlite_insert if is_sqlite else pg_insert
    greatest = func.max if is_sqlite else func.greatest
    for start in range(0, len(rows), _STREAK_USER_CHUNK):
        statement = insert(_ratings).values(rows[start : start + _STREAK_USER_CHUNK])
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["user_id"],
                set_={
                    "current_streak": statement.excluded.current_streak,
                    "last_ac_date": statement.excluded.last_ac_date,
                    "longest_streak": greatest(_ratings.c.longest_streak, statement.excluded.longest_streak),
                },
            )
        )


def completing_problem(
    set_ids: Iterable[str], set_problems: Mapping[str, Collection[str]], solved: Mapping[str, datetime]
) -> str | None:
    """Return the problem whose AC completed the user's earliest-completed set.

    This is the single FULL_CLEAR completion selection, shared with FLAWLESS so
    both badges anchor on the same problem. Among the sets the user has fully
    solved -- non-empty, every problem in ``solved`` -- it picks the one completed
    earliest, ties broken by set id, then the problem within it solved last, ties
    broken by problem id.

    Args:
        set_ids: Candidate set ids.
        set_problems: Current problem ids per set id.
        solved: ``solved_at`` per problem id the user has solved.

    Returns:
        The completing problem id, or None when no candidate set is fully solved.
    """
    qualifying = [sid for sid in set_ids if set_problems[sid] and all(p in solved for p in set_problems[sid])]
    if not qualifying:
        return None
    best_set = min(qualifying, key=lambda sid: (max(solved[p] for p in set_problems[sid]), sid))
    return max(set_problems[best_set], key=lambda p: (solved[p], p))


async def award_full_clear(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Derive FULL_CLEAR for fully-solved problem sets using precomputed membership.

    Batch queries replace the per-submission lookups: problem→sets (with each
    set's class), set→problems, the affected users' active class memberships,
    and their solved problems. Membership is then evaluated in memory for each
    (user, problem) pair in the batch.

    A set counts only for users whose membership in the set's class is
    currently ACTIVE. Set problems are also in the public catalogue, so solving
    them there -- with no membership, or as a member of another class -- does
    not clear a set the user was never assigned. A membership later REMOVED
    revokes the badge on the next full pass.

    The badge is anchored to the AC that finished the set. That is *not* the
    submission in the batch that triggered the evaluation: membership is judged
    against the user's solved set as it stands now, so the qualifying set is
    usually completed by some earlier problem. The anchor is therefore the user's
    first AC on whichever of the set's problems they solved last.

    When several sets qualify it is the one the user completed earliest, chosen
    across every set the batch puts in reach of them rather than per event. Two
    qualifying sets need share no problem, so an answer settled from one event's
    problem could not see the other set at all.

    Every user in the batch is evaluated, holder or not. The result is the
    complete desired FULL_CLEAR state for these users, so skipping the ones who
    already hold it would read as "no longer earned" and revoke them.
    """
    problem_ids = {e.problem_id for e in events}
    user_ids = {e.user_id for e in events}
    if not user_ids:
        return {}
    problem_sets: dict[str, set[str]] = defaultdict(set)
    set_class: dict[str, str] = {}
    for set_id, problem_id, class_id in (
        await session.execute(
            select(
                arena_problem_set_problems.c.problem_set_id,
                arena_problem_set_problems.c.problem_id,
                arena_problem_sets.c.class_id,
            )
            .select_from(
                arena_problem_set_problems.join(
                    arena_problem_sets, arena_problem_sets.c.id == arena_problem_set_problems.c.problem_set_id
                )
            )
            .where(arena_problem_set_problems.c.problem_id.in_(problem_ids))
        )
    ).all():
        problem_sets[problem_id].add(set_id)
        set_class[set_id] = class_id

    active = active_class_members_subquery().subquery()
    user_classes: dict[str, set[str]] = defaultdict(set)
    for class_id, user_id in (
        await session.execute(select(active.c.class_id, active.c.user_id).where(active.c.user_id.in_(user_ids)))
    ).all():
        user_classes[user_id].add(class_id)

    set_ids = {sid for sids in problem_sets.values() for sid in sids}
    set_problems: dict[str, set[str]] = defaultdict(set)
    if set_ids:
        for set_id, problem_id in (
            await session.execute(
                select(arena_problem_set_problems.c.problem_set_id, arena_problem_set_problems.c.problem_id).where(
                    arena_problem_set_problems.c.problem_set_id.in_(set_ids)
                )
            )
        ).all():
            set_problems[set_id].add(problem_id)

    # Solve times, not just membership: the anchor is the last of a set's problems
    # the user solved, which is what completed the set.
    user_solved: dict[str, dict[str, datetime]] = defaultdict(dict)
    for user_id, problem_id, solved_at in (
        await session.execute(
            select(
                arena_problem_solvers.c.user_id,
                arena_problem_solvers.c.problem_id,
                arena_problem_solvers.c.solved_at,
            ).where(arena_problem_solvers.c.user_id.in_(user_ids))
        )
    ).all():
        user_solved[user_id][problem_id] = as_utc(solved_at)

    # Every set the batch puts in reach of a user, gathered before any is chosen.
    # Choosing per event would settle the answer from the first event's problem
    # alone and never see a set that shares no problem with it -- which is the set
    # the user may well have completed first.
    candidate_sets: dict[str, set[str]] = defaultdict(set)
    for event in events:
        classes = user_classes.get(event.user_id, set())
        candidate_sets[event.user_id] |= {
            sid for sid in problem_sets.get(event.problem_id, set()) if set_class[sid] in classes
        }

    completing: dict[str, str] = {}
    for user_id, set_ids_in_reach in candidate_sets.items():
        solved = user_solved.get(user_id, {})
        problem_id = completing_problem(set_ids_in_reach, set_problems, solved)
        if problem_id is not None:
            completing[user_id] = problem_id

    anchors = await load_first_ac_submissions(session, set(completing.items()))
    return {
        (user_id, ArenaBadge.FULL_CLEAR): anchors[(user_id, problem_id)]
        for user_id, problem_id in completing.items()
        if (user_id, problem_id) in anchors
    }
