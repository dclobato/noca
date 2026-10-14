#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The real loop, the real Arena source and the real engine against PostgreSQL.

Only the Dolos binary is replaced, by the fake the engine tests use. The
database is shared with other tests running in parallel and ``select_pending``
returns every due list, so the loop is given a ``ScopedSource``: it delegates
loading and publication to the real adapter and narrows only the selection to
the lists this test created. Each test asserts that an unrelated due list was
left alone.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

from similarity.arena_source import ArenaSimilaritySource
from similarity.cooldown import Cooldown
from similarity.engine import SimilarityEngineError, analyze
from similarity.loop import LoopSettings, SimilarityLoop, Step
from similarity.sources import PendingGrouper
from tests.similarity.arena_source.world import World
from tests.similarity.conftest import FakeDolos

WORDS_A = "alpha beta gamma delta"
WORDS_B = "alpha beta gamma epsilon"  # Jaccard with WORDS_A: 3 shared of 5 distinct = 0.6


class ScopedSource:
    """The real Arena source, with its selection narrowed to a test's own lists."""

    name = "arena"

    def __init__(self, real: ArenaSimilaritySource, own_ids: set[str]) -> None:
        self._real = real
        self.own_ids = own_ids

    async def select_pending(self, limit: int) -> Sequence[PendingGrouper]:
        due = await self._real.select_pending(1_000_000)
        return [item for item in due if item.grouper_id in self.own_ids][:limit]

    async def load(self, pending: PendingGrouper):  # noqa: ANN201
        return await self._real.load(pending)

    async def publish_result(self, pending: PendingGrouper, result) -> bool:  # noqa: ANN001
        return await self._real.publish_result(pending, result)

    async def publish_failure(self, pending: PendingGrouper, error: SimilarityEngineError) -> bool:
        return await self._real.publish_failure(pending, error)


def _loop(source: ScopedSource, fake_dolos: FakeDolos, **kwargs: object) -> SimilarityLoop:
    return SimilarityLoop(
        [source],
        analyze=analyze,
        settings=LoopSettings(
            poll_interval_seconds=0.05, analysis_timeout_seconds=30, dolos_executable=fake_dolos.executable
        ),
        is_paused=lambda: False,
        stop_event=asyncio.Event(),
        logger=logging.getLogger("similarity.test"),
        cooldown=Cooldown(0.05),
        **kwargs,  # type: ignore[arg-type]
    )


async def _closed_list(world: World, *, deadline: datetime | None = None) -> tuple[str, str, str, str, str]:
    """Create a closed, snapshotted list with two students' similar submissions."""
    problem = await world.problem()
    first = await world.user()
    second = await world.user()
    set_id = await world.open_set([problem])
    first_submission = await world.submit(first, problem, set_id, code=WORDS_A)
    second_submission = await world.submit(second, problem, set_id, code=WORDS_B)
    await world.end(set_id, deadline=deadline)
    return set_id, first, second, first_submission, second_submission


@pytest.mark.asyncio
async def test_a_closed_list_is_processed_end_to_end_and_an_unrelated_one_is_left_alone(
    worker_world: World, fake_dolos: FakeDolos
) -> None:
    mine, _, _, sub_a, sub_b = await _closed_list(worker_world)
    sentinel, *_ = await _closed_list(worker_world)
    source = ScopedSource(ArenaSimilaritySource(worker_world.engine), {mine})
    loop = _loop(source, fake_dolos)

    assert await loop.step() is Step.WORKED
    assert await loop.step() is Step.IDLE

    run = await worker_world.run(mine)
    assert run is not None and run["status"] == "completed"
    pairs = await worker_world.pairs(mine)
    assert len(pairs) == 1
    assert pairs[0]["score"] == pytest.approx(0.6)
    assert {pairs[0]["submission_low_id"], pairs[0]["submission_high_id"]} == {sub_a, sub_b}
    assert await worker_world.run(sentinel) is None
    assert await worker_world.pairs(sentinel) == []


@pytest.mark.asyncio
async def test_old_lists_and_lists_closed_while_no_worker_ran_are_processed_oldest_first(
    worker_world: World, fake_dolos: FakeDolos
) -> None:
    now = datetime.now(UTC)
    newer, *_ = await _closed_list(worker_world, deadline=now - timedelta(days=2))
    older, *_ = await _closed_list(worker_world, deadline=now - timedelta(days=40))
    source = ScopedSource(ArenaSimilaritySource(worker_world.engine), {newer, older})
    loop = _loop(source, fake_dolos)

    assert [item.grouper_id for item in await source.select_pending(10)] == [older, newer]
    steps = [await loop.step(), await loop.step(), await loop.step()]

    assert steps == [Step.WORKED, Step.WORKED, Step.IDLE]
    assert (await worker_world.run(older)) is not None
    assert (await worker_world.run(newer)) is not None


@pytest.mark.asyncio
async def test_a_failed_run_is_recorded_once_and_never_retried_on_later_polls(
    worker_world: World, fake_dolos: FakeDolos
) -> None:
    failing, *_ = await _closed_list(worker_world)
    healthy, *_ = await _closed_list(worker_world)
    source = ScopedSource(ArenaSimilaritySource(worker_world.engine), {failing, healthy})
    fake_dolos.configure(exit=3)
    loop = _loop(source, fake_dolos)

    await loop.step()  # failing -> failed run, final
    fake_dolos.configure()  # Dolos healthy again; the failed list must still not be retried
    await loop.step()  # healthy -> completed
    assert await loop.step() is Step.IDLE
    assert await loop.step() is Step.IDLE

    failed_run = await worker_world.run(failing)
    assert failed_run is not None and failed_run["status"] == "failed"
    assert await worker_world.pairs(failing) == []
    completed = await worker_world.run(healthy)
    assert completed is not None and completed["status"] == "completed"
    assert len(fake_dolos.calls()) == 2  # one failing run, one good run; no third


@pytest.mark.asyncio
async def test_a_list_reopened_during_the_analysis_stores_nothing_and_no_failure(
    worker_world: World, fake_dolos: FakeDolos
) -> None:
    mine, *_ = await _closed_list(worker_world)
    real = ArenaSimilaritySource(worker_world.engine)
    source = ScopedSource(real, {mine})
    gate = asyncio.Event()
    reached = asyncio.Event()

    async def blocking_analyze(records, **kwargs):  # noqa: ANN001, ANN202
        reached.set()
        await gate.wait()
        return await analyze(records, **kwargs)

    loop = SimilarityLoop(
        [source],
        analyze=blocking_analyze,
        settings=LoopSettings(0.05, 30, fake_dolos.executable),
        is_paused=lambda: False,
        stop_event=asyncio.Event(),
        logger=logging.getLogger("similarity.test"),
        cooldown=Cooldown(0.05),
    )
    task = asyncio.create_task(loop.step())
    await asyncio.wait_for(reached.wait(), 5)

    await worker_world.reopen(mine)
    gate.set()
    assert await task is Step.WORKED

    assert await worker_world.run(mine) is None
    assert await worker_world.pairs(mine) == []


@pytest.mark.asyncio
async def test_a_crash_before_publication_leaves_the_list_due_for_the_next_process(
    worker_world: World, fake_dolos: FakeDolos
) -> None:
    mine, *_ = await _closed_list(worker_world)
    source = ScopedSource(ArenaSimilaritySource(worker_world.engine), {mine})
    gate = asyncio.Event()
    reached = asyncio.Event()

    async def crashing_analyze(records, **kwargs):  # noqa: ANN001, ANN202
        reached.set()
        await gate.wait()
        raise AssertionError("never reached")

    first = SimilarityLoop(
        [source],
        analyze=crashing_analyze,
        settings=LoopSettings(0.05, 30, fake_dolos.executable),
        is_paused=lambda: False,
        stop_event=(stop := asyncio.Event()),
        logger=logging.getLogger("similarity.test"),
    )
    runner = asyncio.create_task(first.run())
    await asyncio.wait_for(reached.wait(), 5)
    stop.set()  # the process is going away mid-analysis
    await asyncio.wait_for(runner, 5)

    assert await worker_world.run(mine) is None  # nothing was written
    # A new process, with a fresh source object, finds the list again and finishes it.
    restarted = _loop(ScopedSource(ArenaSimilaritySource(worker_world.engine), {mine}), fake_dolos)
    assert await restarted.step() is Step.WORKED
    assert (await worker_world.run(mine)) is not None


@pytest.mark.asyncio
async def test_finding_work_involves_no_valkey_client(worker_world: World, fake_dolos: FakeDolos) -> None:
    import sys

    mine, *_ = await _closed_list(worker_world)
    source = ScopedSource(ArenaSimilaritySource(worker_world.engine), {mine})
    loop = _loop(source, fake_dolos)

    assert await loop.step() is Step.WORKED

    # The loop and the source modules do not even import a Valkey client.
    for module in ("similarity.loop", "similarity.arena_source.source"):
        names = {name.split(".")[0] for name in vars(sys.modules[module])}
        assert "valkey" not in names and "redis" not in names
