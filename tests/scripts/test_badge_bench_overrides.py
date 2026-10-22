#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``run --override``: the runner varies badge batch and chunk sizes, and nothing else (#322)."""

from __future__ import annotations

import pytest

from scripts.badge_bench.cli import _parser
from scripts.badge_bench.runner import apply_overrides
from shared.services import arena_badge_data, arena_badge_reconcile


def test_an_override_sets_an_integer_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", arena_badge_reconcile.USER_BATCH)
    monkeypatch.setattr(arena_badge_data, "LIST_CHUNK", arena_badge_data.LIST_CHUNK)
    applied = apply_overrides(["arena_badge_reconcile.USER_BATCH=250", "arena_badge_data.LIST_CHUNK=7"])
    assert applied == {"arena_badge_reconcile.USER_BATCH": 250, "arena_badge_data.LIST_CHUNK": 7}
    assert arena_badge_reconcile.USER_BATCH == 250
    assert arena_badge_data.LIST_CHUNK == 7


@pytest.mark.parametrize(
    "override",
    [
        "arena_rating.K_FACTOR=3",  # not a badge module
        "arena_badge_reconcile.reconcile_full_pass=3",  # not a constant
        "arena_badge_reconcile.MISSING=3",  # no such constant
        "arena_badge_population.POPULATION_BADGES=3",  # not an integer
        "arena_badge_reconcile.USER_BATCH=0",  # not positive
        "arena_badge_reconcile.USER_BATCH",  # no value
    ],
)
def test_anything_else_is_refused(override: str) -> None:
    original = arena_badge_reconcile.USER_BATCH
    with pytest.raises(ValueError):
        apply_overrides([override])
    assert original == arena_badge_reconcile.USER_BATCH


def test_the_run_command_collects_overrides() -> None:
    args = _parser().parse_args(
        [
            "--admin-dsn",
            "postgresql://bench@localhost:5432/postgres",
            "run",
            "--seed-db",
            "noca_bench_s1m_seed",
            "--label",
            "s1m_batch500",
            "--override",
            "arena_badge_reconcile.USER_BATCH=500",
            "--override",
            "arena_badge_history.HISTORY_YIELD_PER=1000",
        ]
    )
    assert args.overrides == ["arena_badge_reconcile.USER_BATCH=500", "arena_badge_history.HISTORY_YIELD_PER=1000"]
