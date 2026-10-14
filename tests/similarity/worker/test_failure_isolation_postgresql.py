#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A failing Dolos is recorded on the run and leaves the list and its snapshot alone.

The umbrella's acceptance criterion: a Dolos failure is recorded on the run and
shown as "report unavailable", without affecting the list's closing or its
snapshot. These tests drive the real loop, the real Arena source and PostgreSQL
with a fake Dolos that fails in the ways the engine classifies, and compare the
list's own rows before and after.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from sqlalchemy import select

from shared.db_schema.arena import (
    arena_problem_set_membership_snapshots,
    arena_problem_set_problems,
    arena_problem_sets,
)
from similarity.arena_source import ArenaSimilaritySource
from similarity.cooldown import Cooldown
from similarity.engine import analyze
from similarity.loop import LoopSettings, SimilarityLoop, Step
from tests.similarity.arena_source.world import World
from tests.similarity.conftest import FakeDolos
from tests.similarity.worker.test_worker_postgresql import ScopedSource, _closed_list


async def _list_state(world: World, set_id: str) -> dict[str, list[dict[str, Any]]]:
    """Read every row that makes up the list's closing and its snapshot."""
    queries = {
        "set": select(arena_problem_sets).where(arena_problem_sets.c.id == set_id),
        "problems": select(arena_problem_set_problems).where(arena_problem_set_problems.c.problem_set_id == set_id),
        "snapshot": select(arena_problem_set_membership_snapshots).where(
            arena_problem_set_membership_snapshots.c.problem_set_id == set_id
        ),
    }
    state: dict[str, list[dict[str, Any]]] = {}
    async with world.engine.connect() as connection:
        for name, query in queries.items():
            rows = await connection.execute(query)
            state[name] = sorted((dict(row) for row in rows.mappings()), key=repr)
    return state


def _loop(source: ScopedSource, fake_dolos: FakeDolos, timeout_seconds: float) -> SimilarityLoop:
    return SimilarityLoop(
        [source],
        analyze=analyze,
        settings=LoopSettings(
            poll_interval_seconds=0.05,
            analysis_timeout_seconds=timeout_seconds,
            dolos_executable=fake_dolos.executable,
        ),
        is_paused=lambda: False,
        stop_event=asyncio.Event(),
        logger=logging.getLogger("similarity.test"),
        cooldown=Cooldown(0.05),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "timeout_seconds"),
    [
        pytest.param({"exit": 3}, 30.0, id="dolos-exits-with-an-error"),
        pytest.param({"hang": True}, 1.0, id="dolos-exceeds-the-timeout"),
    ],
)
async def test_a_dolos_failure_is_recorded_and_leaves_the_list_and_its_snapshot_untouched(
    worker_world: World, fake_dolos: FakeDolos, scenario: dict[str, Any], timeout_seconds: float
) -> None:
    set_id, *_ = await _closed_list(worker_world)
    before = await _list_state(worker_world, set_id)
    source = ScopedSource(ArenaSimilaritySource(worker_world.engine), {set_id})
    fake_dolos.configure(**scenario)

    assert await _loop(source, fake_dolos, timeout_seconds).step() is Step.WORKED

    run = await worker_world.run(set_id)
    assert run is not None and run["status"] == "failed"
    assert run["failure_code"]
    assert await worker_world.pairs(set_id) == []
    assert await _list_state(worker_world, set_id) == before
    assert before["snapshot"], "the scenario must start from a snapshotted list"
