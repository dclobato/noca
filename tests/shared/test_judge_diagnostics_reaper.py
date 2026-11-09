#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The judge diagnostics retention loop and its lifespan starter (#358)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shared.services import judge_diagnostics_reaper as reaper
from shared.services.contest_report_cache import contest_report_generation_key
from shared.services.judge_diagnostics_retention import PruneBatch, RetentionDomain

pytestmark = pytest.mark.asyncio

LOGGER = logging.getLogger("test-judge-diagnostics-reaper")


class _FakeValkey:
    """Records the keys the report invalidation rotates."""

    def __init__(self) -> None:
        self.keys: list[str] = []

    async def set(self, key: str, _value: str) -> None:
        self.keys.append(key)


def _scripted(batches: list[PruneBatch | Exception], calls: list[tuple[RetentionDomain, str | None]]) -> Any:
    """Return a ``prune_expired_batch`` stand-in that replays ``batches``."""
    pending = list(batches)

    async def prune(
        _session: AsyncSession, *, domain: RetentionDomain, cutoff: datetime, limit: int, after: str | None
    ) -> PruneBatch:
        calls.append((domain, after))
        outcome = pending.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return prune


async def test_each_committed_contest_batch_rotates_its_reports_before_the_next_batch_runs(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[RetentionDomain, str | None]] = []
    first = PruneBatch(candidates_examined=2, last_candidate="b", owners=2, contest_ids=("c1", "c2"))
    monkeypatch.setattr(reaper, "prune_expired_batch", _scripted([first, RuntimeError("batch 2 failed")], calls))
    valkey = _FakeValkey()

    with pytest.raises(RuntimeError, match="batch 2 failed"):
        await reaper.prune_judge_diagnostics_cycle(
            async_sessionmaker(engine),
            retention_days=90,
            domains=[RetentionDomain.CONTEST],
            stop_event=asyncio.Event(),
            valkey=valkey,
            batch_size=2,
        )

    assert valkey.keys == [contest_report_generation_key("c1"), contest_report_generation_key("c2")]
    assert calls == [(RetentionDomain.CONTEST, None), (RetentionDomain.CONTEST, "b")]


async def test_a_short_batch_or_a_refused_lock_ends_the_domain_pass(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[RetentionDomain, str | None]] = []
    batches: list[PruneBatch | Exception] = [
        PruneBatch(candidates_examined=2, last_candidate="b", owners=0),
        PruneBatch(candidates_examined=1, last_candidate="c", owners=1),
        PruneBatch(lock_refused=True),
    ]
    monkeypatch.setattr(reaper, "prune_expired_batch", _scripted(batches, calls))

    totals = await reaper.prune_judge_diagnostics_cycle(
        async_sessionmaker(engine),
        retention_days=90,
        domains=[RetentionDomain.CONTEST, RetentionDomain.SOLUTION_TEST],
        stop_event=asyncio.Event(),
        batch_size=2,
    )

    assert calls == [
        (RetentionDomain.CONTEST, None),
        (RetentionDomain.CONTEST, "b"),
        (RetentionDomain.SOLUTION_TEST, None),
    ]
    assert totals.owners == 1


async def test_disabled_retention_prunes_nothing(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[RetentionDomain, str | None]] = []
    monkeypatch.setattr(reaper, "prune_expired_batch", _scripted([], calls))

    totals = await reaper.prune_judge_diagnostics_cycle(
        async_sessionmaker(engine), retention_days=0, domains=list(RetentionDomain), stop_event=asyncio.Event()
    )

    assert calls == []
    assert totals == reaper.PruneTotals()


async def test_the_loop_runs_at_once_survives_a_failed_cycle_and_stops(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop = asyncio.Event()
    cycles: list[int] = []

    async def cycle(*_args: Any, **_kwargs: Any) -> reaper.PruneTotals:
        cycles.append(len(cycles))
        if len(cycles) == 1:
            raise RuntimeError("database unavailable")
        stop.set()
        return reaper.PruneTotals(owners=3, dispatches=4, case_rows=5)

    monkeypatch.setattr(reaper, "prune_judge_diagnostics_cycle", cycle)
    caplog.set_level(logging.INFO, logger=LOGGER.name)

    await asyncio.wait_for(
        reaper.run_judge_diagnostics_reaper(
            async_sessionmaker(engine),
            poll_interval_seconds=0,
            retention_days=90,
            domains=[RetentionDomain.ARENA],
            stop_event=stop,
            logger=LOGGER,
        ),
        timeout=5,
    )

    assert cycles == [0, 1]
    assert "Judge-diagnostics reaper cycle failed" in caplog.text
    assert "deleted the history of 3 owner(s) (4 dispatch(es), 5 case row(s))" in caplog.text


async def test_the_starter_is_off_when_retention_is_zero(engine: AsyncEngine, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER.name)

    task = reaper.start_judge_diagnostics_reaper(
        async_sessionmaker(engine),
        poll_interval_seconds=3600,
        retention_days=0,
        domains=[RetentionDomain.ARENA],
        stop_event=asyncio.Event(),
        logger=LOGGER,
    )

    assert task is None
    assert "Judge-diagnostics reaper disabled (retention=0)" in caplog.text


async def test_the_starter_runs_the_loop_until_stopped(engine: AsyncEngine) -> None:
    stop = asyncio.Event()

    task = reaper.start_judge_diagnostics_reaper(
        async_sessionmaker(engine),
        poll_interval_seconds=3600,
        retention_days=90,
        domains=[RetentionDomain.ARENA],
        stop_event=stop,
        logger=LOGGER,
    )

    assert task is not None
    assert task.get_name() == "judge-diagnostics-reaper"
    stop.set()
    await asyncio.wait_for(task, timeout=5)
