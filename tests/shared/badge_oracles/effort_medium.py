#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Oracle: HAT_TRICK and COMEBACK over a user's attempt list, as at ``4d31f19a``.

HAT_TRICK kept every AC of the last 24 hours in a deque; #322 keeps one latest
AC time per problem instead.
"""

from __future__ import annotations

from collections import deque
from datetime import timedelta

from shared.enumerations import ArenaBadge
from tests.shared.badge_oracles.anchors import Attempt

Awards = dict[ArenaBadge, str]

_HAT_TRICK_PROBLEMS = 3
_HAT_TRICK_WINDOW = timedelta(hours=24)
_COMEBACK_GAP = timedelta(hours=720)
_EXPLORER_CATEGORIES = 5


def hat_trick_awards(attempts: list[Attempt]) -> Awards:
    """Derive HAT_TRICK: the AC completing 3 distinct problems within 24 hours.

    The window is inclusive: exactly 24 hours between first and last counts.
    """
    window: deque[Attempt] = deque()
    counts: dict[str, int] = {}
    for attempt in attempts:
        if not attempt.is_ac:
            continue
        window.append(attempt)
        counts[attempt.problem_id] = counts.get(attempt.problem_id, 0) + 1
        while attempt.created_at - window[0].created_at > _HAT_TRICK_WINDOW:
            gone = window.popleft().problem_id
            counts[gone] -= 1
            if not counts[gone]:
                del counts[gone]
        if len(counts) >= _HAT_TRICK_PROBLEMS:
            return {ArenaBadge.HAT_TRICK: attempt.submission_id}
    return {}


def comeback_awards(attempts: list[Attempt]) -> Awards:
    """Derive COMEBACK: an AC at least 720 hours after the user's previous submission.

    Every submission counts as the predecessor -- any problem, any result,
    including pending ones. The first submission of the account never qualifies.
    """
    for previous, attempt in zip(attempts, attempts[1:], strict=False):
        if attempt.is_ac and attempt.created_at - previous.created_at >= _COMEBACK_GAP:
            return {ArenaBadge.COMEBACK: attempt.submission_id}
    return {}
