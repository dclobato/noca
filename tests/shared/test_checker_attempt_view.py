#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Which retained checker attempts a page shows, and to whom (#15)."""

from __future__ import annotations

import signal
from dataclasses import replace

import pytest

from shared.enumerations import OutputCheckerFailureReason
from shared.services.checker_attempt_view import (
    FAILURE_REASON_LABELS,
    CheckerAttemptView,
    case_attempts,
    clean_feedback,
    stopping_case_ordinal,
)


def _attempt(ordinal: int, number: int, verdict: str | None = "WA", reason: str | None = None) -> CheckerAttemptView:
    """Build an attempt; a verdict means a clean exit, a reason an internal failure.

    Args:
        ordinal: The checked case.
        number: The attempt number.
        verdict: The clean verdict, or ``None``.
        reason: The failure reason value, or ``None``.

    Returns:
        CheckerAttemptView: The attempt.
    """
    return CheckerAttemptView(
        test_case_ordinal=ordinal,
        attempt_number=number,
        exit_code=1 if verdict else None,
        exit_signal=None,
        wall_time_ms=5,
        memory_kb=1024,
        stdout_bytes=12,
        stdout_excerpt=f"case {ordinal} attempt {number}",
        stdout_truncated=False,
        stderr_excerpt="",
        checker_verdict=verdict,
        failure_reason=reason,
    )


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([(1, "AC"), (2, "AC"), (3, "WA")], 3),
        ([(1, "AC"), (2, None)], 2),
        ([(3, "AC"), (1, "AC"), (2, "AC")], 3),
        ([(1, "AC"), (2, "TLE")], 2),
        ([], None),
    ],
    ids=["failing", "internal-failure", "all-accepted", "contestant-failure", "no-results"],
)
def test_the_stopping_case_is_the_first_unaccepted_or_the_last_run(
    results: list[tuple[int, str | None]], expected: int | None
) -> None:
    """A failure or a missing verdict stops the run; otherwise its last case does."""
    assert stopping_case_ordinal(results) == expected


def test_attempts_left_over_from_an_earlier_case_are_not_feedback() -> None:
    """After a TLE on case 3, case 2's accepted attempt is not case 3's feedback."""
    leftover = [_attempt(2, 1, verdict="AC")]
    stopped_on = stopping_case_ordinal([(1, "AC"), (2, "AC"), (3, "TLE")])

    assert case_attempts(leftover, stopped_on) == []
    assert clean_feedback(leftover, stopped_on) is None


def test_a_clean_retry_after_a_crash_shows_only_the_retry() -> None:
    """The crashed first attempt stays staff-only; the submitter sees attempt 2."""
    attempts = [_attempt(4, 2, verdict="WA"), _attempt(4, 1, verdict=None, reason="signal")]

    assert [attempt.attempt_number for attempt in case_attempts(attempts, 4)] == [1, 2]
    feedback = clean_feedback(attempts, 4)
    assert feedback is not None
    assert feedback.attempt_number == 2


def test_a_latest_internal_failure_gives_no_feedback() -> None:
    """A contract failure on the stopping case leaves the submitter nothing to read."""
    attempts = [_attempt(2, 1, verdict=None, reason=OutputCheckerFailureReason.CONTRACT_EXIT.value)]

    assert clean_feedback(attempts, 2) is None


def test_a_final_accepted_attempt_is_feedback() -> None:
    """Unlike the interactive UI, the checker's final AC message is shown."""
    attempts = [_attempt(5, 1, verdict="AC")]

    feedback = clean_feedback(attempts, stopping_case_ordinal([(4, "AC"), (5, "AC")]))
    assert feedback is not None
    assert feedback.checker_verdict == "AC"


def test_no_stopping_case_matches_nothing() -> None:
    """A run without results has no case to attach attempts to."""
    assert case_attempts([_attempt(1, 1)], None) == []


def test_staff_details_name_the_signal_and_the_failure() -> None:
    """A crash shows its signal by name and its typed reason in words."""
    crashed = replace(
        _attempt(1, 1, verdict=None, reason=OutputCheckerFailureReason.SIGNAL.value),
        exit_signal=signal.SIGSEGV,
    )

    assert crashed.signal_description is not None
    assert "SIGSEGV" in crashed.signal_description
    assert crashed.failure_label == "Killed by a signal"
    assert _attempt(1, 1).failure_label is None


def test_every_failure_reason_has_wording() -> None:
    """No typed reason renders as its raw value."""
    assert set(FAILURE_REASON_LABELS) == {reason.value for reason in OutputCheckerFailureReason}
