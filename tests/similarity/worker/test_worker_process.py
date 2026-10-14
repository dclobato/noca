#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The worker process: startup, durable pause, concurrency and bounded shutdown.

The orchestration is the real one. Only the edges are replaced: the Valkey
runtime, the engine and the source are controlled doubles, and the durable
pause state lives in a real (SQLite) ``arena_worker_pause_state`` table.
"""

from __future__ import annotations

import asyncio
import signal
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import yaml
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from shared.db_schema.arena import arena_worker_pause_state
from shared.services.valkey_service import WorkerClass
from shared.services.worker_pause_state import bump_worker_pause_state
from similarity import worker
from similarity.worker import ShutdownBudget
from tests.similarity.worker.doubles import ScriptedEngine, ScriptedSource

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKER_ID = "similarity-test"
FAST = ShutdownBudget(drain=0.3, cancel=0.2, presence=0.3, runtime=0.3, dispose=0.3)


class FakeRuntime:
    """A Valkey runtime double whose operations can be made to hang."""

    hang_stop = False
    instances: list[FakeRuntime] = []

    def __init__(self, **_: Any) -> None:
        self.started = False
        self.stopped = False
        FakeRuntime.instances.append(self)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        if FakeRuntime.hang_stop:
            await asyncio.Event().wait()
        self.stopped = True


class FakeEngine:
    """An engine double that delegates connections to the real SQLite engine."""

    def __init__(self, real: AsyncEngine, *, hang_dispose: bool = False) -> None:
        self._real = real
        self.disposed = False
        self.hang_dispose = hang_dispose

    def connect(self) -> Any:
        return self._real.connect()

    async def dispose(self) -> None:
        if self.hang_dispose:
            await asyncio.Event().wait()
        self.disposed = True


@pytest_asyncio.fixture
async def sqlite_engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pause.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(arena_worker_pause_state.create)
    yield engine
    await engine.dispose()


class Harness:
    """Wires ``similarity.worker`` to doubles and records what happened."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, engine: AsyncEngine) -> None:
        self.monkeypatch = monkeypatch
        self.heartbeat = tmp_path / "heartbeat"
        self.engine = FakeEngine(engine)
        self.real_engine = engine
        self.source = ScriptedSource(["g1", "g2"])
        self.analysis = ScriptedEngine()
        self.offline_calls = 0
        self.command_loop_started = False
        self.hang_presence_retirement = False
        self.hang_last_job = False
        self.hang_command_loop = False
        FakeRuntime.hang_stop = False
        FakeRuntime.instances = []

    def install(self) -> None:
        patch = self.monkeypatch.setattr
        settings = worker.settings
        patch(settings, "SIMILARITY_HEARTBEAT_FILE", str(self.heartbeat))
        patch(settings, "SIMILARITY_HEARTBEAT_INTERVAL_SECONDS", 0.05)
        patch(settings, "SIMILARITY_PAUSE_RECONCILE_SECONDS", 0.05)
        patch(settings, "SIMILARITY_POLL_INTERVAL_SECONDS", 0.05)
        patch(settings, "SIMILARITY_WORKER_ID", WORKER_ID)
        patch(settings, "WORKER_COMMAND_SECRET", "")
        patch(worker, "VALKEY_CALL_TIMEOUT_SECONDS", 0.1)

        async def _noop(*args: Any, **kwargs: Any) -> None:
            return None

        async def _version(executable: str = "dolos") -> str:
            return "2.9.3"

        async def _presence(runtime: Any, **kwargs: Any) -> None:
            await kwargs["stop_event"].wait()

        async def _offline(*args: Any, **kwargs: Any) -> None:
            self.offline_calls += 1
            if self.hang_presence_retirement:
                await asyncio.Event().wait()

        async def _last_job(*args: Any, **kwargs: Any) -> None:
            if self.hang_last_job:
                await asyncio.Event().wait()

        async def _command_loop(*args: Any, **kwargs: Any) -> None:
            self.command_loop_started = True
            if self.hang_command_loop:
                await asyncio.Event().wait()  # ignores the stop event on purpose
            await kwargs["stop_event"].wait()

        patch(worker, "wait_for_db", _noop)
        patch(worker, "wait_for_valkey", _noop)
        patch(worker, "create_engine", lambda url: self.engine)
        patch(worker, "engine_version", _version)
        patch(worker, "ValkeyRuntime", FakeRuntime)
        patch(worker, "build_sources", lambda engine: (self.source,))
        patch(worker, "analyze", self.analysis)
        patch(worker, "worker_presence_loop", _presence)
        patch(worker, "mark_worker_offline", _offline)
        patch(worker, "prune_all_stale_workers", _noop)
        patch(worker, "publish_worker_last_job", _last_job)
        patch(worker, "worker_command_loop", _command_loop)

    async def set_paused(self, paused: bool) -> None:
        async with AsyncSession(self.real_engine) as session:
            await bump_worker_pause_state(
                session,
                worker_class=WorkerClass.SIMILARITY.value,
                worker_id=WORKER_ID,
                paused=paused,
                paused_by="admin@example.test",
            )
            await session.commit()

    def loads(self) -> list[str]:
        return [grouper for kind, grouper in self.source.events if kind == "load"]


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sqlite_engine: AsyncEngine) -> Harness:
    item = Harness(monkeypatch, tmp_path, sqlite_engine)
    item.install()
    return item


async def _until(condition: Callable[[], bool], *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


def _stop_worker() -> None:
    signal.raise_signal(signal.SIGTERM)


@pytest.mark.asyncio
async def test_worker_processes_due_lists_without_any_valkey_message(harness: Harness) -> None:
    task = asyncio.create_task(worker.run_similarity_worker(budget=FAST))
    await _until(lambda: harness.source.published == ["g1", "g2"])

    _stop_worker()
    await asyncio.wait_for(task, 5)

    assert FakeRuntime.instances[0].stopped is True
    assert harness.engine.disposed is True
    assert not harness.heartbeat.exists()
    assert harness.offline_calls == 1


@pytest.mark.asyncio
async def test_durable_pause_at_startup_selects_nothing_until_resumed_without_a_signal(harness: Harness) -> None:
    await harness.set_paused(True)
    task = asyncio.create_task(worker.run_similarity_worker(budget=FAST))

    await asyncio.sleep(0.4)
    assert harness.source.events == []  # not even a selection while paused

    await harness.set_paused(False)  # no Valkey command: only the durable row changes
    await _until(lambda: harness.source.published == ["g1", "g2"])

    _stop_worker()
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_pause_row_written_while_running_is_adopted_by_the_reconcile_loop(harness: Harness) -> None:
    harness.analysis.gate = asyncio.Event()
    task = asyncio.create_task(worker.run_similarity_worker(budget=FAST))
    await asyncio.wait_for(harness.analysis.started.wait(), 3)

    await harness.set_paused(True)
    await asyncio.sleep(0.3)  # several reconcile intervals, with the analysis still blocked
    harness.analysis.gate.set()
    await _until(lambda: harness.source.published == ["g1"])
    await asyncio.sleep(0.3)

    assert harness.loads() == ["g1"]  # the running analysis finished; g2 was never started
    _stop_worker()
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_heartbeat_keeps_refreshing_while_an_analysis_blocks(harness: Harness) -> None:
    harness.analysis.gate = asyncio.Event()
    task = asyncio.create_task(worker.run_similarity_worker(budget=FAST))
    await asyncio.wait_for(harness.analysis.started.wait(), 3)
    first = harness.heartbeat.stat().st_mtime_ns

    await _until(lambda: harness.heartbeat.stat().st_mtime_ns > first)

    harness.analysis.gate.set()
    _stop_worker()
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_startup_read_error_fails_closed_and_runs_the_whole_cleanup(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(engine: Any, worker_id: str, flag: Any) -> None:
        raise ConnectionError("cannot read the pause state")

    monkeypatch.setattr(worker, "load_durable_pause_state", broken)

    with pytest.raises(ConnectionError):
        await worker.run_similarity_worker(budget=FAST)

    assert harness.source.events == []
    assert FakeRuntime.instances[0].started is True
    assert harness.engine.disposed is True
    assert not harness.heartbeat.exists()


@pytest.mark.asyncio
async def test_unavailable_dolos_refuses_to_start_and_releases_the_database(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from similarity.engine import DolosUnavailableError

    async def missing(executable: str = "dolos") -> str:
        raise DolosUnavailableError("the Dolos executable could not be found")

    monkeypatch.setattr(worker, "engine_version", missing)

    with pytest.raises(DolosUnavailableError):
        await worker.run_similarity_worker(budget=FAST)

    assert harness.engine.disposed is True
    assert FakeRuntime.instances == []


@pytest.mark.asyncio
async def test_hung_valkey_and_a_running_analysis_still_shut_down_within_the_budget(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker.settings, "WORKER_COMMAND_SECRET", "secret")
    harness.hang_presence_retirement = True
    harness.hang_last_job = True
    harness.hang_command_loop = True
    FakeRuntime.hang_stop = True
    harness.analysis.gate = asyncio.Event()  # never released
    task = asyncio.create_task(worker.run_similarity_worker(budget=FAST))
    await asyncio.wait_for(harness.analysis.started.wait(), 3)
    assert harness.command_loop_started

    started = time.monotonic()
    _stop_worker()
    await asyncio.wait_for(task, FAST.total + 2)
    elapsed = time.monotonic() - started

    assert elapsed < FAST.total + 1.0
    assert harness.analysis.cancelled is True
    assert harness.source.published == [] and harness.source.failed == []
    assert harness.engine.disposed is True
    assert not harness.heartbeat.exists()


@pytest.mark.asyncio
async def test_a_hung_pool_disposal_does_not_hold_the_process(harness: Harness) -> None:
    harness.engine.hang_dispose = True
    task = asyncio.create_task(worker.run_similarity_worker(budget=FAST))
    await _until(lambda: harness.source.published == ["g1", "g2"])

    started = time.monotonic()
    _stop_worker()
    await asyncio.wait_for(task, FAST.total + 2)

    assert time.monotonic() - started < FAST.total + 1.0


@pytest.mark.asyncio
async def test_a_hung_valkey_call_on_the_work_path_does_not_stop_the_polling(harness: Harness) -> None:
    harness.hang_last_job = True  # every publish_worker_last_job never answers
    task = asyncio.create_task(worker.run_similarity_worker(budget=FAST))

    await _until(lambda: harness.source.published == ["g1", "g2"], timeout=5)

    _stop_worker()
    await asyncio.wait_for(task, 5)


async def _slow_to_cancel(seconds: float) -> None:
    """A step that, once cancelled, takes ``seconds`` to unwind (or ignores it)."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        await asyncio.sleep(seconds)
        raise


@pytest.mark.asyncio
async def test_a_step_that_is_slow_to_cancel_is_abandoned_at_its_bound() -> None:
    started = time.monotonic()

    await worker._bounded(_slow_to_cancel(1.0), 0.05, "slow step")

    assert time.monotonic() - started < 0.4  # the bound, not the cleanup, decides


@pytest.mark.asyncio
async def test_a_step_that_ignores_cancellation_does_not_hold_the_shutdown() -> None:
    release = asyncio.Event()

    async def stubborn() -> None:
        while not release.is_set():
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:  # noqa: PERF203 - the point of the test
                continue

    started = time.monotonic()
    await worker._bounded(stubborn(), 0.05, "stubborn step")
    elapsed = time.monotonic() - started
    release.set()  # let the abandoned task end so the event loop can close
    await asyncio.sleep(0.05)

    assert elapsed < 0.4


@pytest.mark.asyncio
async def test_drain_abandons_a_task_that_outlives_its_cancel_grace() -> None:
    stop = asyncio.Event()
    stop.set()

    release = asyncio.Event()

    async def never_ends() -> None:
        while not release.is_set():
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:  # noqa: PERF203 - the point of the test
                continue

    task = asyncio.ensure_future(never_ends())
    started = time.monotonic()
    failure = await worker._drain([task], stop, 0.05, 0.05)
    elapsed = time.monotonic() - started
    release.set()  # let the abandoned task end so the event loop can close
    await asyncio.wait_for(task, 1)

    assert failure is None
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_a_pool_disposal_that_unwinds_slowly_does_not_exceed_the_budget(harness: Harness) -> None:
    async def slow_dispose() -> None:
        await _slow_to_cancel(1.0)

    harness.engine.dispose = slow_dispose  # type: ignore[method-assign]
    task = asyncio.create_task(worker.run_similarity_worker(budget=FAST))
    await _until(lambda: harness.source.published == ["g1", "g2"])

    started = time.monotonic()
    _stop_worker()
    await asyncio.wait_for(task, FAST.total + 2)

    assert time.monotonic() - started < FAST.total + 0.5


def test_the_shutdown_budget_fits_inside_the_compose_grace_period() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml.sample").read_text(encoding="utf-8"))
    grace = compose["services"]["similarity"]["stop_grace_period"]

    assert grace.endswith("s")
    assert worker.SHUTDOWN_BUDGET.total < float(grace.removesuffix("s"))
