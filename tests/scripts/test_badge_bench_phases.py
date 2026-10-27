#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The staging/page split of a full pass: one boundary, the same in every tree that has it (#322).

``build_pass_population`` returning is the boundary. Minimal instrumentation always
times it when the tree under test has it, and still starts on a tree without it
(the #321 reference); the first page's history read falls after it.
"""

from __future__ import annotations

import random
import sys
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import shared.services.arena_badges as badges
from scripts.badge_bench import metrics
from scripts.badge_bench.metrics import StageTimer, install, select_targets, uninstall
from scripts.badge_bench.report import phases
from shared.services import arena_badge_population, arena_badge_reconcile
from tests.shared.badge_population_world import T0, build_world
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401

_ROOT = "shared.services.arena_badges"
_PREFIXES = ("shared.services.arena_badge", "shared.services.arena_notification_service")
_PASS = "compute_badge_awards > reconcile_full_pass"


def _stages(staging: float, full: float) -> dict[str, Any]:
    return {
        "compute_badge_awards": {"seconds": full + 1.0},
        _PASS: {"seconds": full},
        f"{_PASS} > build_pass_population": {"seconds": staging},
        f"{_PASS} > apply_badge_awards": {"seconds": 0.5},
    }


def test_the_split_is_staging_and_the_rest_of_the_pass() -> None:
    assert phases({"stages": _stages(201.0, 673.0)}) == {"staging": 201.0, "pages": 472.0, "full_pass": 673.0}


def test_no_split_without_the_marker_or_the_pass() -> None:
    stages = _stages(1.0, 2.0)
    del stages[f"{_PASS} > build_pass_population"]
    assert phases({"stages": stages}) is None
    assert phases({"stages": {"compute_badge_awards": {"seconds": 1.0}}}) is None
    assert phases(None) is None


def test_minimal_times_the_marker_when_the_tree_has_it() -> None:
    names = {name for name, _ in select_targets(_PREFIXES, _ROOT, minimal=True).values()}
    assert "build_pass_population" in names
    assert "page_badges" not in names  # minimal stays minimal


def test_minimal_starts_on_a_tree_without_the_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "PHASE_MARKERS", (("shared.services.arena_badge_absent", "build_pass_population"),))
    assert "shared.services.arena_badge_absent" not in sys.modules
    names = {name for name, _ in select_targets(_PREFIXES, _ROOT, minimal=True).values()}
    assert "build_pass_population" not in names
    assert "reconcile_full_pass" in names


@pytest.mark.asyncio
async def test_the_first_page_runs_after_staging_returns(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build_world(session, random.Random(5), now=T0)
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 2)
    timer = StageTimer()
    install(timer, select_targets(_PREFIXES, _ROOT, minimal=True))
    seen: list[str] = []
    page_badges = arena_badge_reconcile.page_badges

    async def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(timer.path)
        return await page_badges(*args, **kwargs)

    monkeypatch.setattr(arena_badge_reconcile, "page_badges", spy)
    try:
        async with session.begin_nested() as savepoint:
            # Through the module, as the runner calls it, so the wrapped root is used.
            await badges.compute_badge_awards(session, full_reconcile=True, now=T0 + timedelta(hours=3))
            await savepoint.rollback()
    finally:
        uninstall()
    assert len(seen) > 1, "the world must span several pages"
    assert all("build_pass_population" not in path for path in seen)
    assert set(seen) == {_PASS}, set(seen)
    assert timer.stages[f"{_PASS} > build_pass_population"]["calls"] == 1
    assert not hasattr(arena_badge_population.build_pass_population, "__badge_bench_original__")  # uninstalled


def test_range_staging_is_reported_inside_staging() -> None:
    stages = _stages(201.0, 673.0) | {f"{_PASS} > build_pass_population > stage_read_ranges": {"seconds": 12.5}}
    split = phases({"stages": stages})
    assert split == {"staging": 201.0, "pages": 472.0, "full_pass": 673.0, "range_staging": 12.5}


def test_minimal_times_range_staging_when_the_tree_has_it() -> None:
    names = {name for name, _ in select_targets(_PREFIXES, _ROOT, minimal=True).values()}
    assert "stage_read_ranges" in names


@pytest.mark.asyncio
async def test_range_staging_is_timed_within_staging_on_postgresql(
    postgres_badge_session: AsyncSession,  # noqa: F811
) -> None:
    session = postgres_badge_session
    await build_world(session, random.Random(6), now=T0)
    timer = StageTimer()
    install(timer, select_targets(_PREFIXES, _ROOT, minimal=True))
    try:
        async with session.begin_nested() as savepoint:
            await badges.compute_badge_awards(session, full_reconcile=True, now=T0 + timedelta(hours=3))
            await savepoint.rollback()
    finally:
        uninstall()
    path = f"{_PASS} > build_pass_population > stage_read_ranges"
    assert timer.stages[path]["calls"] == 1
    assert set(phases({"stages": timer.stages}) or {}) == {"staging", "pages", "full_pass", "range_staging"}
