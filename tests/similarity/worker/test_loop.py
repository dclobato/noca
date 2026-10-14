#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The polling loop against a controlled source and a controlled engine."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import pytest

from similarity.cooldown import Cooldown
from similarity.engine import (
    DolosOutputError,
    DolosTimeoutError,
    DolosUnavailableError,
    InvalidInputError,
    SimilarityEngineError,
)
from similarity.loop import LoopSettings, SimilarityLoop, Step
from tests.similarity.worker.doubles import ScriptedEngine, ScriptedSource, record

SETTINGS = LoopSettings(poll_interval_seconds=0.05, analysis_timeout_seconds=30)
LOGGER = logging.getLogger("similarity.test")


def build(
    *sources: ScriptedSource,
    engine: ScriptedEngine | None = None,
    paused: list[bool] | None = None,
    cooldown: Cooldown | None = None,
    on_attempt: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[SimilarityLoop, ScriptedEngine, asyncio.Event]:
    engine = engine or ScriptedEngine()
    stop = asyncio.Event()
    flag = paused if paused is not None else [False]
    loop = SimilarityLoop(
        sources,
        analyze=engine,
        settings=SETTINGS,
        is_paused=lambda: flag[0],
        stop_event=stop,
        logger=LOGGER,
        on_attempt=on_attempt,
        cooldown=cooldown or Cooldown(0.05),
    )
    return loop, engine, stop


async def drain(loop: SimilarityLoop, *, limit: int = 20) -> list[Step]:
    steps: list[Step] = []
    for _ in range(limit):
        step = await loop.step()
        steps.append(step)
        if step is not Step.WORKED:
            break
    return steps


@pytest.mark.asyncio
async def test_zero_pending_waits_and_never_calls_the_engine() -> None:
    source = ScriptedSource([])
    loop, engine, _ = build(source)

    assert await loop.step() is Step.IDLE
    assert engine.calls == []


@pytest.mark.asyncio
async def test_groupers_are_processed_one_at_a_time_in_the_source_order() -> None:
    source = ScriptedSource(["g1", "g2", "g3"])
    loop, engine, _ = build(source)

    steps = await drain(loop)

    assert engine.calls == ["g1", "g2", "g3"]
    assert source.published == ["g1", "g2", "g3"]
    assert engine.max_running == 1
    assert steps[-1] is Step.IDLE


@pytest.mark.asyncio
async def test_a_failure_is_published_once_and_the_next_list_is_processed() -> None:
    source = ScriptedSource(["g1", "g2"])
    engine = ScriptedEngine()
    engine.errors["g1"] = DolosOutputError("bad report")
    loop, _, _ = build(source, engine=engine)

    await drain(loop)
    await loop.step()

    assert source.failed == ["g1"]
    assert source.published == ["g2"]
    assert engine.calls == ["g1", "g2"]  # the failed one is final: never analysed again


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [DolosTimeoutError("t"), InvalidInputError("i"), DolosOutputError("o")])
async def test_engine_failures_are_recorded_as_failed_runs(error: SimilarityEngineError) -> None:
    source = ScriptedSource(["g1"])
    engine = ScriptedEngine()
    engine.errors["g1"] = error
    loop, _, _ = build(source, engine=engine)

    assert await loop.step() is Step.WORKED
    assert source.failed == ["g1"]


@pytest.mark.asyncio
async def test_an_unavailable_dolos_is_infrastructure_not_a_failed_run() -> None:
    source = ScriptedSource(["g1"])
    engine = ScriptedEngine()
    engine.errors["g1"] = DolosUnavailableError("missing")
    loop, _, _ = build(source, engine=engine)

    assert await loop.step() is Step.BACKOFF
    assert source.failed == [] and source.published == []
    assert source.due == ["g1"]


@pytest.mark.asyncio
async def test_a_stale_publication_stores_no_failure_and_is_held_briefly() -> None:
    source = ScriptedSource(["g1", "g2"])
    source.script("g1", "stale")
    loop, engine, _ = build(source)

    await drain(loop)

    assert source.failed == []
    assert source.published == ["g2"]
    assert engine.calls.count("g1") == 1  # held, so g2 was served instead of retrying g1


@pytest.mark.asyncio
async def test_a_database_error_on_publication_waits_and_keeps_the_list_due() -> None:
    source = ScriptedSource(["g1"])
    source.script("g1", "db", "ok")
    loop, engine, _ = build(source)

    assert await loop.step() is Step.BACKOFF
    assert source.due == ["g1"] and source.failed == []
    assert await loop.step() is Step.WORKED  # re-selected, a new PendingGrouper, now published
    assert source.published == ["g1"]
    assert engine.calls == ["g1", "g1"]


@pytest.mark.asyncio
async def test_database_errors_on_select_and_load_wait_without_spinning() -> None:
    source = ScriptedSource(["g1"])
    source.select_error = ConnectionError("down")
    loop, engine, _ = build(source)

    assert await loop.step() is Step.BACKOFF
    assert engine.calls == []

    source.select_error = None

    async def failing_load(pending):  # noqa: ANN001, ANN202
        raise ConnectionError("down")

    source.load = failing_load  # type: ignore[method-assign]
    assert await loop.step() is Step.BACKOFF
    assert engine.calls == [] and source.due == ["g1"]


@pytest.mark.asyncio
async def test_run_waits_one_poll_interval_after_a_backoff() -> None:
    source = ScriptedSource(["g1"])
    source.select_error = ConnectionError("down")
    loop, _, stop = build(source)
    task = asyncio.create_task(loop.run())

    await asyncio.sleep(0.4)
    stop.set()
    await asyncio.wait_for(task, 2)

    selects = [event for event in source.events if event[0] == "select"]
    assert 2 <= len(selects) <= 12  # about one per 0.05 s, not thousands


@pytest.mark.asyncio
async def test_an_invalid_result_is_not_a_failure_and_is_never_retried_in_a_tight_loop() -> None:
    source = ScriptedSource(["g1", "g2"])
    source.script("g1", "invalid", "invalid", "invalid")
    cooldown = Cooldown(0.2)
    loop, engine, _ = build(source, cooldown=cooldown)

    await drain(loop)

    assert source.failed == []
    assert source.published == ["g2"]  # the list behind it is still served
    assert engine.calls.count("g1") == 1
    assert source.due == ["g1"]
    # The hold doubles on a repeat.
    first = cooldown.hold("x")
    second = cooldown.hold("x")
    assert second == first * 2


@pytest.mark.asyncio
async def test_a_held_list_is_retried_after_its_hold_expires() -> None:
    source = ScriptedSource(["g1"])
    source.script("g1", "invalid", "ok")
    loop, _, _ = build(source, cooldown=Cooldown(0.05))

    assert await loop.step() is Step.WORKED
    assert await loop.step() is Step.IDLE  # held
    await asyncio.sleep(0.08)
    assert await loop.step() is Step.WORKED

    assert source.published == ["g1"]


@pytest.mark.asyncio
async def test_an_empty_load_is_analysed_and_published_as_usual() -> None:
    source = ScriptedSource(["g1"])

    async def empty_load(pending):  # noqa: ANN001, ANN202
        source.events.append(("load", pending.grouper_id))
        return []

    source.load = empty_load  # type: ignore[method-assign]
    loop, engine, _ = build(source)

    assert await loop.step() is Step.WORKED
    assert engine.calls == ["empty"]
    assert source.failed == []


@pytest.mark.asyncio
async def test_a_pending_grouper_is_never_loaded_twice() -> None:
    source = ScriptedSource(["g1"], always_due=True)
    loop, _, _ = build(source, cooldown=Cooldown(0.0))

    for _ in range(3):
        assert await loop.step() is Step.WORKED

    loads = [event for event in source.events if event[0] == "load"]
    assert len(loads) == 3  # each from its own selection; the source asserts a reuse


@pytest.mark.asyncio
async def test_two_sources_are_both_served_and_a_busy_first_does_not_starve_the_second() -> None:
    first = ScriptedSource(["a1"], name="first", always_due=True)
    second = ScriptedSource(["b1"], name="second")
    loop, _, _ = build(first, second, cooldown=Cooldown(0.0))

    for _ in range(4):
        await loop.step()

    assert second.published == ["b1"]
    assert len(first.published) >= 1


@pytest.mark.asyncio
async def test_paused_loop_selects_nothing() -> None:
    source = ScriptedSource(["g1"])
    loop, _, _ = build(source, paused=[True])

    assert await loop.step() is Step.PAUSED
    assert source.events == []


@pytest.mark.asyncio
async def test_a_pause_adopted_while_selection_is_blocked_starts_nothing() -> None:
    source = ScriptedSource(["g1"])
    flag = [False]
    gate = asyncio.Event()

    async def blocked() -> None:
        await gate.wait()

    source.select_hook = blocked
    loop, engine, _ = build(source, paused=flag)
    task = asyncio.create_task(loop.step())
    await asyncio.sleep(0.02)

    flag[0] = True
    gate.set()

    assert await task is Step.PAUSED
    assert [event for event in source.events if event[0] == "load"] == []
    assert engine.calls == []


@pytest.mark.asyncio
async def test_a_pause_adopted_during_an_analysis_lets_it_finish_but_starts_no_other() -> None:
    source = ScriptedSource(["g1", "g2"])
    engine = ScriptedEngine()
    engine.gate = asyncio.Event()
    flag = [False]
    loop, _, _ = build(source, engine=engine, paused=flag)

    task = asyncio.create_task(loop.step())
    await asyncio.wait_for(engine.started.wait(), 2)
    flag[0] = True
    engine.gate.set()

    assert await task is Step.WORKED
    assert source.published == ["g1"]
    assert await loop.step() is Step.PAUSED
    assert engine.calls == ["g1"]


@pytest.mark.asyncio
async def test_resume_continues_with_the_next_list() -> None:
    source = ScriptedSource(["g1"])
    flag = [True]
    loop, _, _ = build(source, paused=flag)

    assert await loop.step() is Step.PAUSED
    flag[0] = False

    assert await loop.step() is Step.WORKED
    assert source.published == ["g1"]


@pytest.mark.asyncio
async def test_stop_cancels_an_analysis_and_publishes_nothing() -> None:
    source = ScriptedSource(["g1"])
    engine = ScriptedEngine()
    engine.gate = asyncio.Event()
    loop, _, stop = build(source, engine=engine)
    task = asyncio.create_task(loop.run())
    await asyncio.wait_for(engine.started.wait(), 2)

    stop.set()
    await asyncio.wait_for(task, 2)

    assert engine.cancelled is True
    assert source.published == [] and source.failed == []
    assert source.due == ["g1"]


@pytest.mark.asyncio
async def test_a_presence_failure_does_not_stop_the_analysis() -> None:
    source = ScriptedSource(["g1"])

    async def failing(name: str) -> None:
        raise ConnectionError("valkey down")

    loop, _, _ = build(source, on_attempt=failing)

    assert await loop.step() is Step.WORKED
    assert source.published == ["g1"]


@pytest.mark.asyncio
async def test_logs_never_carry_source_code_or_participant_ids(caplog: pytest.LogCaptureFixture) -> None:
    secret_code = "SECRET_SOURCE_CODE_MARKER"
    secret_participant = "participant-marker-77"
    source = ScriptedSource(["g1"])

    async def marked_load(pending):  # noqa: ANN001, ANN202
        source._loads[pending.grouper_id] = pending
        return [
            record("g1", secret_participant, "s1", code=secret_code),
            record("g1", "other", "s2", code=secret_code),
        ]

    source.load = marked_load  # type: ignore[method-assign]
    engine = ScriptedEngine()
    engine.errors["g1"] = DolosOutputError("report invalid")
    loop, _, _ = build(source, engine=engine)

    with caplog.at_level(logging.DEBUG):
        await loop.step()

    text = caplog.text
    assert "similarity.loop.failed" in text
    assert secret_code not in text and secret_participant not in text
