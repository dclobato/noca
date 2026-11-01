#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Budget and delay arithmetic of judgment recovery."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from autojudge.recovery_policy import is_exhausted, max_attempts, next_retry_at


@pytest.mark.parametrize("max_requeues", [1, 3, 20])
def test_budget_is_one_initial_attempt_plus_the_retries(max_requeues: int) -> None:
    """``N`` retries mean ``N + 1`` claims, and the last claim is the one that exhausts."""
    assert max_attempts(max_requeues) == max_requeues + 1
    assert not is_exhausted(max_requeues, max_requeues)
    assert is_exhausted(max_requeues + 1, max_requeues)


def test_zero_claims_never_exhaust_and_lowering_the_ceiling_exhausts_earlier() -> None:
    """A fresh judgment is claimable; a lower ceiling applies to the already-spent count."""
    assert not is_exhausted(0, 1)
    assert not is_exhausted(2, 3)
    assert is_exhausted(2, 1)


def test_retry_instant_is_failure_time_plus_delay() -> None:
    """The delay is measured from the failure, not from any earlier instant."""
    now = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
    assert next_retry_at(now, 600) == now + timedelta(minutes=10)
