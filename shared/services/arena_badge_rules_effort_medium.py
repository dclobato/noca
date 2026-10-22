#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Medium-effort Arena badge rules that need no problem-set data.

HAT_TRICK and COMEBACK are windows over the user's own history; EXPLORER and
FULL_HOUSE compare solved problems with the *current* category taxonomy. All are
functions of the user's attempts in canonical ``(created_at, id)`` order,
returning ``{badge: anchoring submission id}``; HAT_TRICK and COMEBACK are
accumulators fed one attempt at a time (#322), with list wrappers.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from shared.enumerations import ArenaBadge
from shared.services.arena_badge_attempts import Attempt
from shared.services.arena_badge_rules_effort_low import feed_all

__all__ = ["ComebackRule", "HatTrickRule", "category_awards", "comeback_awards", "hat_trick_awards"]

Awards = dict[ArenaBadge, str]

_HAT_TRICK_PROBLEMS = 3
_HAT_TRICK_WINDOW = timedelta(hours=24)
_COMEBACK_GAP = timedelta(hours=720)
_EXPLORER_CATEGORIES = 5


class HatTrickRule:
    """HAT_TRICK: the AC completing 3 distinct problems within 24 hours.

    The window is inclusive: exactly 24 hours between first and last counts. A
    problem is in the window exactly when its latest AC is, so the state is one
    time per problem, pruned as the window moves -- bounded by distinct problems,
    not by how densely a user submits (#322).
    """

    def __init__(self) -> None:
        """Start with an empty window."""
        self._latest: dict[str, datetime] = {}
        self._anchor: str | None = None

    def feed(self, attempt: Attempt) -> None:
        """Slide the window to this AC and grant when it holds three problems."""
        if self._anchor is not None or not attempt.is_ac:
            return
        self._latest[attempt.problem_id] = attempt.created_at
        start = attempt.created_at - _HAT_TRICK_WINDOW
        self._latest = {problem: at for problem, at in self._latest.items() if at >= start}
        if len(self._latest) >= _HAT_TRICK_PROBLEMS:
            self._anchor = attempt.submission_id
            self._latest.clear()

    @property
    def state_size(self) -> int:
        """Return how many problems the window holds."""
        return len(self._latest)

    def awards(self) -> Awards:
        """Return HAT_TRICK if earned."""
        return {ArenaBadge.HAT_TRICK: self._anchor} if self._anchor else {}


class ComebackRule:
    """COMEBACK: an AC at least 720 hours after the user's previous submission.

    Every submission counts as the predecessor -- any problem, any result,
    including pending ones. The first submission of the account never qualifies.
    """

    def __init__(self) -> None:
        """Start with no previous submission."""
        self._previous: datetime | None = None
        self._anchor: str | None = None

    def feed(self, attempt: Attempt) -> None:
        """Grant the first AC that ends a gap of 720 hours or more."""
        previous = self._previous
        gap = attempt.created_at - previous if previous is not None else None
        if self._anchor is None and attempt.is_ac and gap is not None and gap >= _COMEBACK_GAP:
            self._anchor = attempt.submission_id
        self._previous = attempt.created_at

    def awards(self) -> Awards:
        """Return COMEBACK if earned."""
        return {ArenaBadge.COMEBACK: self._anchor} if self._anchor else {}


def hat_trick_awards(attempts: list[Attempt]) -> Awards:
    """Derive HAT_TRICK: the AC completing 3 distinct problems within 24 hours."""
    return feed_all(HatTrickRule(), attempts)


def comeback_awards(attempts: list[Attempt]) -> Awards:
    """Derive COMEBACK: an AC at least 720 hours after the user's previous submission."""
    return feed_all(ComebackRule(), attempts)


def category_awards(attempts: list[Attempt], categories_of: dict[str, set[str]], universe: set[str]) -> Awards:
    """Derive EXPLORER and FULL_HOUSE from the current category taxonomy.

    Args:
        attempts: The user's attempts in canonical order.
        categories_of: Current category ids per problem id.
        universe: Currently non-empty category ids.

    Returns:
        EXPLORER anchored to the first AC reaching 5 covered categories, and
        FULL_HOUSE to the first AC covering the whole non-empty universe. An
        empty universe awards no FULL_HOUSE.
    """
    awards: Awards = {}
    covered: set[str] = set()
    for attempt in attempts:
        if not attempt.is_ac:
            continue
        covered |= categories_of.get(attempt.problem_id, set())
        if ArenaBadge.EXPLORER not in awards and len(covered) >= _EXPLORER_CATEGORIES:
            awards[ArenaBadge.EXPLORER] = attempt.submission_id
        if ArenaBadge.FULL_HOUSE not in awards and universe and universe <= covered:
            awards[ArenaBadge.FULL_HOUSE] = attempt.submission_id
        if len(awards) == 2:
            break
    return awards
