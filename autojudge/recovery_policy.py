#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Attempt-budget and retry-delay rules shared by Web and Arena judgment recovery.

The budget is ``NOCA_JUDGE_REAPER_MAX_REQUEUE_COUNT`` retries after the first
attempt, so a judgment may be claimed ``max_requeues + 1`` times. The delay is
``NOCA_JUDGE_REAPER_STALE_THRESHOLD_MINUTES``. These helpers hold no state and
do no I/O: PostgreSQL stores the counter and the deadline, this module only
decides what they mean.
"""

from __future__ import annotations

from datetime import datetime, timedelta

RETRY_EXHAUSTED_HOLD_REASON = "retry_exhausted"
"""``hold_reason`` of a judgment whose attempt budget is spent."""

BUDGET_UNKNOWN_HOLD_REASON = "budget_unknown"
"""``hold_reason`` of an in-flight Web judgment migrated without audit evidence of its attempts."""


def max_attempts(max_requeues: int) -> int:
    """Return how many claims a judgment may ever receive.

    Args:
        max_requeues: Retries allowed after the initial attempt.

    Returns:
        ``max_requeues + 1``.
    """
    return max_requeues + 1


def is_exhausted(attempt_count: int, max_requeues: int) -> bool:
    """Return whether ``attempt_count`` claims have spent the whole budget.

    Args:
        attempt_count: Durable number of claims already made.
        max_requeues: Retries allowed after the initial attempt.

    Returns:
        ``True`` when no further claim is allowed.
    """
    return attempt_count >= max_attempts(max_requeues)


def next_retry_at(now: datetime, delay_seconds: float) -> datetime:
    """Return the earliest instant a captured failure may be claimed again.

    Args:
        now: Instant the failure was recorded.
        delay_seconds: Minimum delay before another dispatch.

    Returns:
        ``now`` plus the delay.
    """
    return now + timedelta(seconds=delay_seconds)
