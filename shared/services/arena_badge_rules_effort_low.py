#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Low-effort Arena badge rules, derived from one user's complete attempt history.

Each rule is an accumulator fed the user's attempts one at a time in canonical
``(created_at, id)`` order, keeping only what the rule needs -- a flag, a count
per problem, the problems of each local day -- so a full pass never holds a
user's history (#322). ``awards()`` returns ``{badge: anchoring submission id}``
for the badges the history earns. The anchor is always the AC that first
completes the requirement, which is what keeps it stable across reconciliations.
The ``*_awards(attempts)`` functions feed a list to the same accumulator for the
incremental pass. See ``docs/ARENA_BADGES.md``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Protocol

import pytz

from shared.enumerations import ArenaBadge, Verdict
from shared.services.arena_badge_attempts import Attempt

__all__ = [
    "PROBLEM_COUNT_THRESHOLDS",
    "AttemptRule",
    "LocalTimeRule",
    "MarathonRule",
    "NeverSurrenderRule",
    "PolyglotRule",
    "ProblemCountRule",
    "SyntaxSlayerRule",
    "feed_all",
    "local_time_awards",
    "marathon_awards",
    "never_surrender_awards",
    "polyglot_awards",
    "problem_count_awards",
    "syntax_slayer_awards",
]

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


class AttemptRule(Protocol):
    """A badge rule fed one user's attempts in canonical order."""

    def feed(self, attempt: Attempt) -> None:
        """Take the next attempt."""

    def awards(self) -> Awards:
        """Return the badges the attempts fed so far earn."""


def feed_all(rule: AttemptRule, attempts: Iterable[Attempt]) -> Awards:
    """Feed ``attempts`` to ``rule`` and return its awards."""
    for attempt in attempts:
        rule.feed(attempt)
    return rule.awards()


class LocalTimeRule:
    """EARLY_RISER, SANTAS_HELPER and NEW_YEAR_CODER from the local send time.

    Anchored to the user's first qualifying AC. The local zone is the user's
    current one, so a location change can grant or revoke these.
    """

    def __init__(self) -> None:
        """Start with nothing earned."""
        self._awards: Awards = {}

    def feed(self, attempt: Attempt) -> None:
        """Grant what this AC's local time earns."""
        if not attempt.is_ac:
            return
        local = attempt.created_at.astimezone(pytz.timezone(attempt.timezone))
        if _EARLY_RISER_HOURS[0] <= local.hour < _EARLY_RISER_HOURS[1]:
            self._awards.setdefault(ArenaBadge.EARLY_RISER, attempt.submission_id)
        if (local.month, local.day) == (12, 25):
            self._awards.setdefault(ArenaBadge.SANTAS_HELPER, attempt.submission_id)
        if (local.month, local.day) == (1, 1):
            self._awards.setdefault(ArenaBadge.NEW_YEAR_CODER, attempt.submission_id)

    def awards(self) -> Awards:
        """Return the local-time badges earned."""
        return dict(self._awards)


class SyntaxSlayerRule:
    """SYNTAX_SLAYER: an AC whose immediately preceding attempt on the problem is a CE.

    Every attempt on the problem counts, including ones with no result, so an
    unjudged attempt between the CE and the AC breaks the adjacency. The state is
    whether each problem's latest attempt was a CE.
    """

    def __init__(self) -> None:
        """Start with no attempts seen."""
        self._after_ce: dict[str, bool] = {}
        self._anchor: str | None = None

    def feed(self, attempt: Attempt) -> None:
        """Record the attempt and grant the first AC that follows a CE."""
        if self._anchor is None and attempt.is_ac and self._after_ce.get(attempt.problem_id, False):
            self._anchor = attempt.submission_id
        self._after_ce[attempt.problem_id] = attempt.verdict == Verdict.CE.value

    def awards(self) -> Awards:
        """Return SYNTAX_SLAYER if earned."""
        return {ArenaBadge.SYNTAX_SLAYER: self._anchor} if self._anchor else {}


class NeverSurrenderRule:
    """NEVER_SURRENDER: an AC preceded by at least 10 current WAs on its problem."""

    def __init__(self) -> None:
        """Start with no WAs counted."""
        self._wrong: dict[str, int] = {}
        self._anchor: str | None = None

    def feed(self, attempt: Attempt) -> None:
        """Count a WA, or grant the first AC after ten of them."""
        if self._anchor is not None:
            return
        if attempt.is_ac and self._wrong.get(attempt.problem_id, 0) >= _NEVER_SURRENDER_WA:
            self._anchor = attempt.submission_id
        elif attempt.verdict == Verdict.WA.value:
            self._wrong[attempt.problem_id] = self._wrong.get(attempt.problem_id, 0) + 1

    def awards(self) -> Awards:
        """Return NEVER_SURRENDER if earned."""
        return {ArenaBadge.NEVER_SURRENDER: self._anchor} if self._anchor else {}


class PolyglotRule:
    """POLYGLOT: the AC that brings the distinct language ids with an AC to 5."""

    def __init__(self) -> None:
        """Start with no languages seen."""
        self._seen: set[str] = set()
        self._anchor: str | None = None

    def feed(self, attempt: Attempt) -> None:
        """Count the AC's language, granting at the fifth."""
        if self._anchor is not None or not attempt.is_ac:
            return
        self._seen.add(attempt.language_id)
        if len(self._seen) >= _POLYGLOT_LANGUAGES:
            self._anchor = attempt.submission_id

    def awards(self) -> Awards:
        """Return POLYGLOT if earned."""
        return {ArenaBadge.POLYGLOT: self._anchor} if self._anchor else {}


class MarathonRule:
    """MARATHON: the AC that makes 5 distinct solved problems on one local day.

    Every local day keeps its problems, not just the latest day: local dates do
    not move monotonically with ``created_at``. A DST rollback -- America/St_Johns
    on 2009-11-01, where 02:30 UTC is November 1 locally and 02:31 UTC is October
    31 -- returns to a day already left behind.
    """

    def __init__(self) -> None:
        """Start with no days seen."""
        self._by_day: dict[date, set[str]] = {}
        self._anchor: str | None = None

    def feed(self, attempt: Attempt) -> None:
        """Add the AC's problem to its local day, granting at the fifth."""
        if self._anchor is not None or not attempt.is_ac:
            return
        day = attempt.created_at.astimezone(pytz.timezone(attempt.timezone)).date()
        problems = self._by_day.setdefault(day, set())
        problems.add(attempt.problem_id)
        if len(problems) >= _MARATHON_PROBLEMS:
            self._anchor = attempt.submission_id
            self._by_day.clear()

    def awards(self) -> Awards:
        """Return MARATHON if earned."""
        return {ArenaBadge.MARATHON: self._anchor} if self._anchor else {}


class ProblemCountRule:
    """The N-distinct-problems badges.

    Problems are ordered by their first live AC ``(created_at, id)``; each level is
    anchored to the AC that reaches the Nth problem.
    """

    def __init__(self) -> None:
        """Start with no problems solved."""
        self._seen: set[str] = set()
        self._awards: Awards = {}

    def feed(self, attempt: Attempt) -> None:
        """Count the AC's problem the first time, anchoring the levels it reaches."""
        if not attempt.is_ac or attempt.problem_id in self._seen:
            return
        self._seen.add(attempt.problem_id)
        for threshold, badge in PROBLEM_COUNT_THRESHOLDS:
            if len(self._seen) == threshold:
                self._awards[badge] = attempt.submission_id

    def awards(self) -> Awards:
        """Return the problem-count levels reached."""
        return dict(self._awards)


def local_time_awards(attempts: list[Attempt]) -> Awards:
    """Derive EARLY_RISER, SANTAS_HELPER and NEW_YEAR_CODER from local send time."""
    return feed_all(LocalTimeRule(), attempts)


def syntax_slayer_awards(attempts: list[Attempt]) -> Awards:
    """Derive SYNTAX_SLAYER: an AC whose immediately preceding attempt on the problem is a CE."""
    return feed_all(SyntaxSlayerRule(), attempts)


def never_surrender_awards(attempts: list[Attempt]) -> Awards:
    """Derive NEVER_SURRENDER: an AC preceded by at least 10 current WAs on its problem."""
    return feed_all(NeverSurrenderRule(), attempts)


def polyglot_awards(attempts: list[Attempt]) -> Awards:
    """Derive POLYGLOT: the AC that brings the distinct language ids with an AC to 5."""
    return feed_all(PolyglotRule(), attempts)


def marathon_awards(attempts: list[Attempt]) -> Awards:
    """Derive MARATHON: the AC that makes 5 distinct solved problems on one local day."""
    return feed_all(MarathonRule(), attempts)


def problem_count_awards(attempts: list[Attempt]) -> Awards:
    """Derive the N-distinct-problems badges."""
    return feed_all(ProblemCountRule(), attempts)
