#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The live-judge watchdog snapshot and the case budgets that reach it."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from autojudge.types import ProblemLimits
from autojudge.types import case_budget_ms as autojudge_case_budget_ms
from shared.services.interactive_watchdog import (
    WatchdogBudget,
    WatchdogCeiling,
    build_watchdog_view,
    case_budget_ms,
    read_watchdog_ceiling,
    summarize_watchdog,
)
from shared.services.valkey_service.worker_presence import WorkerClass, WorkerPresence, publish_worker_presence

_NOW = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)


def _worker(worker_id: str, seconds: int | None, *, online: bool = True) -> WorkerPresence:
    return WorkerPresence(
        worker_class=WorkerClass.AUTOJUDGE,
        worker_id=worker_id,
        started_at=_NOW,
        last_seen_at=_NOW,
        online=online,
        interactive_watchdog_seconds=seconds,
    )


def test_no_workers_is_unknown() -> None:
    """With no autojudge at all there is nothing to report."""
    ceiling = summarize_watchdog([])
    assert ceiling.seconds is None
    assert ceiling.unknown_reason == "no judge is online."


def test_only_offline_workers_is_unknown_even_with_values() -> None:
    """A stopped judge cannot judge, so its value -- lower or missing -- does not count."""
    ceiling = summarize_watchdog([_worker("old", 10, online=False), _worker("gone", None, online=False)])
    assert ceiling == WatchdogCeiling(seconds=None, live_workers=0, unreported_workers=0)


def test_differing_live_values_report_the_minimum() -> None:
    """A job can land on any worker, so the strictest one is shown."""
    ceiling = summarize_watchdog([_worker("a", 300), _worker("b", 60), _worker("c", 120)])
    assert ceiling.seconds == 60
    assert ceiling.live_workers == 3
    assert ceiling.unknown_reason == ""


def test_offline_lower_value_does_not_lower_the_minimum() -> None:
    """Offline rows are ignored whatever they carry."""
    ceiling = summarize_watchdog([_worker("live", 300), _worker("offline", 5, online=False)])
    assert ceiling.seconds == 300


def test_offline_worker_without_value_does_not_make_it_unknown() -> None:
    """Missing metadata on an offline worker has no effect."""
    assert summarize_watchdog([_worker("live", 90), _worker("offline", None, online=False)]).seconds == 90


def test_any_unreported_live_worker_makes_the_ceiling_unknown() -> None:
    """An older judge may enforce less than every reporting one, so no minimum is guessed."""
    ceiling = summarize_watchdog([_worker("new", 600), _worker("old", None)])
    assert ceiling.seconds is None
    assert ceiling.live_workers == 2
    assert ceiling.unreported_workers == 1
    assert ceiling.unknown_reason == "1 of 2 live judges do not report it."


@pytest.mark.asyncio
async def test_missing_runtime_is_unavailable() -> None:
    """An application without Valkey still renders, with an unknown ceiling."""
    ceiling = await read_watchdog_ceiling(None)
    assert ceiling.seconds is None
    assert ceiling.unavailable is True
    assert ceiling.unknown_reason == "the judges' status could not be read."


class _BrokenClient:
    async def hgetall(self, key: str) -> Any:
        raise ConnectionError("valkey down")


@pytest.mark.asyncio
async def test_unreadable_presence_is_unavailable() -> None:
    """A Valkey failure degrades to unknown instead of failing the page."""
    ceiling = await read_watchdog_ceiling(_BrokenClient())
    assert ceiling.unavailable is True
    assert ceiling.seconds is None


@pytest.mark.asyncio
async def test_reads_live_autojudges_against_real_valkey_db_15(valkey_client: Any) -> None:
    """End to end over real presence records, ignoring other worker classes."""
    for worker_class, worker_id, seconds in (
        (WorkerClass.AUTOJUDGE, "judge-a", 300),
        (WorkerClass.AUTOJUDGE, "judge-b", 60),
        (WorkerClass.MAILER, "mailer-1", None),
    ):
        await publish_worker_presence(
            valkey_client,
            worker_class=worker_class,
            worker_id=worker_id,
            started_at=_NOW,
            ttl_seconds=60,
            interactive_watchdog_seconds=seconds,
        )

    ceiling = await read_watchdog_ceiling(valkey_client)

    assert ceiling == WatchdogCeiling(seconds=60, live_workers=2)


@pytest.mark.parametrize(
    ("budget_ms", "conflicts"),
    [(59_999, False), (60_000, True), (60_001, True)],
)
def test_budget_conflicts_at_or_above_the_watchdog(budget_ms: int, conflicts: bool) -> None:
    """Equality counts, compared in whole milliseconds."""
    view = build_watchdog_view(WatchdogCeiling(seconds=60, live_workers=1), [WatchdogBudget("C", budget_ms)])
    assert bool(view.conflicts) is conflicts


def test_only_conflicting_budgets_are_listed() -> None:
    """Each language group is judged on its own budget."""
    budgets = [WatchdogBudget("C++", 70_000), WatchdogBudget("Python 3", 2_000)]
    view = build_watchdog_view(WatchdogCeiling(seconds=60, live_workers=1), budgets)
    assert view.conflicts == (WatchdogBudget("C++", 70_000),)


def test_unknown_ceiling_raises_no_conflict() -> None:
    """Without a known watchdog nothing can be compared."""
    view = build_watchdog_view(WatchdogCeiling(seconds=None), [WatchdogBudget("C", 10_000_000)])
    assert view.conflicts == ()


@pytest.mark.parametrize(("time_limit_ms", "repetitions"), [(1000, 1), (7000, 10), (500, 0), (2500, 3)])
def test_case_budget_matches_the_judge(time_limit_ms: int, repetitions: int) -> None:
    """The HTTP-side rule stays identical to the one that sets PROBLEM_TIME_LIMIT."""
    limits = ProblemLimits(
        time_limit_ms=time_limit_ms,
        memory_limit_kb=262_144,
        pids_limit=64,
        output_limit_in_bytes=1024,
        repetitions=repetitions,
    )
    assert case_budget_ms(time_limit_ms, repetitions) == autojudge_case_budget_ms(limits)


def test_single_run_budget_is_the_time_limit() -> None:
    """Arena's budget: one run, so the case budget equals the problem's limit."""
    assert case_budget_ms(4321, 1) == 4321
