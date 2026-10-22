#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Oracle: the low-effort badge rules over a user's attempt list, as at ``4d31f19a``.

#322 turned each rule into a streaming accumulator fed one attempt at a time.
"""

from __future__ import annotations

from datetime import date

import pytz

from shared.enumerations import ArenaBadge, Verdict
from tests.shared.badge_oracles.anchors import Attempt

Awards = dict[ArenaBadge, str]

PROBLEM_COUNT_THRESHOLDS: tuple[tuple[int, ArenaBadge], ...] = (
    (10, ArenaBadge.PROBLEMS_10),
    (25, ArenaBadge.PROBLEMS_25),
    (50, ArenaBadge.PROBLEMS_50),
    (100, ArenaBadge.PROBLEMS_100),
    (250, ArenaBadge.PROBLEMS_250),
    (500, ArenaBadge.PROBLEMS_500),
    (1000, ArenaBadge.PROBLEMS_1000),
)
_EARLY_RISER_HOURS = (5, 7)  # [05:00, 07:00) local
_NEVER_SURRENDER_WA = 10
_POLYGLOT_LANGUAGES = 5
_MARATHON_PROBLEMS = 5


def local_time_awards(attempts: list[Attempt]) -> Awards:
    """Derive EARLY_RISER, SANTAS_HELPER and NEW_YEAR_CODER from local send time.

    Anchored to the user's first qualifying AC. The local zone is the user's
    current one, so a location change can grant or revoke these.
    """
    awards: Awards = {}
    for attempt in attempts:
        if not attempt.is_ac:
            continue
        local = attempt.created_at.astimezone(pytz.timezone(attempt.timezone))
        if _EARLY_RISER_HOURS[0] <= local.hour < _EARLY_RISER_HOURS[1]:
            awards.setdefault(ArenaBadge.EARLY_RISER, attempt.submission_id)
        if (local.month, local.day) == (12, 25):
            awards.setdefault(ArenaBadge.SANTAS_HELPER, attempt.submission_id)
        if (local.month, local.day) == (1, 1):
            awards.setdefault(ArenaBadge.NEW_YEAR_CODER, attempt.submission_id)
    return awards


def syntax_slayer_awards(attempts: list[Attempt]) -> Awards:
    """Derive SYNTAX_SLAYER: an AC whose immediately preceding attempt on the problem is a CE.

    Every attempt on the problem counts, including ones with no result, so an
    unjudged attempt between the CE and the AC breaks the adjacency.
    """
    previous: dict[str, Attempt] = {}
    best: Attempt | None = None
    for attempt in attempts:
        before = previous.get(attempt.problem_id)
        if attempt.is_ac and before is not None and before.verdict == Verdict.CE.value and best is None:
            best = attempt
        previous[attempt.problem_id] = attempt
    return {ArenaBadge.SYNTAX_SLAYER: best.submission_id} if best else {}


def never_surrender_awards(attempts: list[Attempt]) -> Awards:
    """Derive NEVER_SURRENDER: an AC preceded by at least 10 current WAs on its problem."""
    wrong: dict[str, int] = {}
    for attempt in attempts:
        if attempt.is_ac and wrong.get(attempt.problem_id, 0) >= _NEVER_SURRENDER_WA:
            return {ArenaBadge.NEVER_SURRENDER: attempt.submission_id}
        if attempt.verdict == Verdict.WA.value:
            wrong[attempt.problem_id] = wrong.get(attempt.problem_id, 0) + 1
    return {}


def polyglot_awards(attempts: list[Attempt]) -> Awards:
    """Derive POLYGLOT: the AC that brings the distinct language ids with an AC to 5."""
    seen: set[str] = set()
    for attempt in attempts:
        if attempt.is_ac:
            seen.add(attempt.language_id)
            if len(seen) >= _POLYGLOT_LANGUAGES:
                return {ArenaBadge.POLYGLOT: attempt.submission_id}
    return {}


def marathon_awards(attempts: list[Attempt]) -> Awards:
    """Derive MARATHON: the AC that makes 5 distinct solved problems on one local day."""
    by_day: dict[date, set[str]] = {}
    for attempt in attempts:
        if not attempt.is_ac:
            continue
        day = attempt.created_at.astimezone(pytz.timezone(attempt.timezone)).date()
        problems = by_day.setdefault(day, set())
        problems.add(attempt.problem_id)
        if len(problems) >= _MARATHON_PROBLEMS:
            return {ArenaBadge.MARATHON: attempt.submission_id}
    return {}


def problem_count_awards(attempts: list[Attempt]) -> Awards:
    """Derive the N-distinct-problems badges.

    Problems are ordered by their first live AC ``(created_at, id)``; each level is
    anchored to the AC that reaches the Nth problem.
    """
    firsts: list[Attempt] = []
    seen: set[str] = set()
    for attempt in attempts:
        if attempt.is_ac and attempt.problem_id not in seen:
            seen.add(attempt.problem_id)
            firsts.append(attempt)
    return {
        badge: firsts[threshold - 1].submission_id
        for threshold, badge in PROBLEM_COUNT_THRESHOLDS
        if len(firsts) >= threshold
    }
