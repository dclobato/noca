#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The interactive watchdog as the live autojudges enforce it, for problem authors.

``NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS`` is read only by the autojudge, and
hosts may run different values, so Web and Arena never guess it: each autojudge
publishes the value it enforces in its worker-presence heartbeat, and this module
reads those records.

The result is a **snapshot of the live judges**, reported as the lowest value,
because a submission can land on any worker and the strictest one ends a case
first. It is deliberately conservative about what it does not know: a live
autojudge that publishes no value (an older release) makes the whole ceiling
unknown instead of being skipped or replaced by the default, since that worker
may enforce a lower watchdog than every worker that does report one.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from shared.services.valkey_service.worker_presence import (
    WorkerClass,
    WorkerPresence,
    WorkerPresenceClient,
    list_workers,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WatchdogCeiling:
    """The lowest interactive watchdog among the live autojudges.

    Attributes:
        seconds: The lowest published watchdog, or ``None`` when it is unknown.
        live_workers: Autojudges currently online.
        unreported_workers: Live autojudges that publish no valid value.
        unavailable: Whether worker presence could not be read at all.
    """

    seconds: int | None
    live_workers: int = 0
    unreported_workers: int = 0
    unavailable: bool = False

    @property
    def unknown_reason(self) -> str:
        """Why the ceiling is unknown, as the page states it; empty when known."""
        if self.seconds is not None:
            return ""
        if self.unavailable:
            return "the judges' status could not be read."
        if self.live_workers == 0:
            return "no judge is online."
        return f"{self.unreported_workers} of {self.live_workers} live judges do not report it."


@dataclass(frozen=True)
class WatchdogBudget:
    """The whole-test-case time budget a set of submission languages receives.

    Attributes:
        label: Which languages it applies to, as the page names them.
        budget_ms: The case budget, ``PROBLEM_TIME_LIMIT`` as the validator sees it.
    """

    label: str
    budget_ms: int


@dataclass(frozen=True)
class InteractiveWatchdogView:
    """What the validator page shows about the watchdog.

    Attributes:
        ceiling: The live-judge snapshot.
        conflicts: Budgets at or above the ceiling; empty when it is unknown.
    """

    ceiling: WatchdogCeiling
    conflicts: tuple[WatchdogBudget, ...] = ()


def case_budget_ms(time_limit_ms: int, repetitions: int) -> int:
    """Return the wall-time budget for one whole test case.

    Mirrors ``autojudge.types.case_budget_ms``, which sets ``PROBLEM_TIME_LIMIT``;
    the HTTP modules cannot import the autojudge, and a test pins the two together.

    Args:
        time_limit_ms: The per-run time limit.
        repetitions: How many times each case runs; below one counts as one.

    Returns:
        int: Milliseconds available to all repetitions of one test case together.
    """
    return time_limit_ms * max(1, repetitions)


def summarize_watchdog(workers: Iterable[WorkerPresence]) -> WatchdogCeiling:
    """Reduce autojudge presence rows to the lowest watchdog among the live ones.

    Offline rows are ignored whatever they carry: the durable registry outlives a
    stopped worker, and only running workers can judge.

    Args:
        workers: Autojudge presence rows, as ``list_workers`` returns them.

    Returns:
        WatchdogCeiling: The minimum, or unknown when no autojudge is live or any
        live one publishes no valid value.
    """
    live = [worker for worker in workers if worker.online]
    known = [worker.interactive_watchdog_seconds for worker in live if worker.interactive_watchdog_seconds is not None]
    unreported = len(live) - len(known)
    if not live or unreported:
        return WatchdogCeiling(seconds=None, live_workers=len(live), unreported_workers=unreported)
    return WatchdogCeiling(seconds=min(known), live_workers=len(live))


async def read_watchdog_ceiling(client: WorkerPresenceClient | None) -> WatchdogCeiling:
    """Read the watchdog snapshot, never failing the page that asks for it.

    Args:
        client: The application's Valkey runtime, or ``None`` when it has none.

    Returns:
        WatchdogCeiling: The snapshot, or an unavailable one when presence cannot
        be read.
    """
    if client is None:
        return WatchdogCeiling(seconds=None, unavailable=True)
    try:
        workers = await list_workers(client, WorkerClass.AUTOJUDGE)
    except Exception:  # noqa: BLE001 - an advisory must never break the editor
        logger.warning("Could not read autojudge presence for the watchdog note", exc_info=True)
        return WatchdogCeiling(seconds=None, unavailable=True)
    return summarize_watchdog(workers)


def build_watchdog_view(ceiling: WatchdogCeiling, budgets: Sequence[WatchdogBudget]) -> InteractiveWatchdogView:
    """Pair the snapshot with the budgets that reach it.

    A budget conflicts when it is at or above the watchdog: the watchdog also
    covers the validator's own work, so a case that may use the whole budget can
    be stopped on the strictest judge before the validator decides. Comparison is
    in whole milliseconds, with no rounding.

    Args:
        ceiling: The live-judge snapshot.
        budgets: The problem's case budgets.

    Returns:
        InteractiveWatchdogView: The view for the validator page.
    """
    if ceiling.seconds is None:
        return InteractiveWatchdogView(ceiling=ceiling)
    threshold_ms = ceiling.seconds * 1000
    return InteractiveWatchdogView(
        ceiling=ceiling,
        conflicts=tuple(budget for budget in budgets if budget.budget_ms >= threshold_ms),
    )
