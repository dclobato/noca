#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Similarity worker process.

Single-replica worker that finds due groupers in PostgreSQL and drives them
through the engine one at a time. No queue or message is involved in finding
work: a grouper stays due in the database until its result is published, so
work that became due while the worker was down is found when it returns.

Valkey carries presence and a signed pause nudge only. The durable pause state
lives in PostgreSQL and is re-read on its own task, so a Valkey that never
answers can delay a nudge but can neither hide a pause nor stop the polling.

Entry point: ``main`` (console script ``noca-similarity``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shlex
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from shared.app_logging import configure_logging, log_settings
from shared.enumerations import Environment
from shared.services.startup_wait import wait_for_db, wait_for_valkey
from shared.services.valkey_service import (
    LivePauseFlag,
    ValkeyRuntime,
    WorkerClass,
    mark_worker_offline,
    prune_all_stale_workers,
    publish_worker_last_job,
    reconcile_worker_pause_state,
    resolve_worker_id,
    worker_command_loop,
    worker_presence_loop,
)
from shared.services.worker_heartbeat import heartbeat_loop, remove_heartbeat, touch_heartbeat
from shared.services.worker_pause_state import read_worker_pause_state
from similarity.config import settings
from similarity.database import create_engine
from similarity.engine import analyze, engine_version
from similarity.loop import LoopSettings, SimilarityLoop
from similarity.registry import build_sources

try:
    APP_VERSION = version("noca-similarity")
except PackageNotFoundError:
    APP_VERSION = "dev"

logger = logging.getLogger(__name__)

#: Longest a Valkey call on the work path may take before it is abandoned.
VALKEY_CALL_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class ShutdownBudget:
    """Sequential bounds of a shutdown; their sum is the worst case.

    Docker's default stop grace is 10 s, so the Compose service sets a longer
    one; ``tests`` assert that the sum stays below it.

    Every bound is a real limit: a task that is cancelled and then ignores the
    cancellation, or cleans up slowly, is abandoned rather than awaited.

    Attributes:
        drain: Time the running tasks get to end before they are cancelled.
        cancel: Time a cancelled task gets to unwind before it is abandoned.
        presence: Retiring presence in Valkey, as one best-effort step.
        runtime: Stopping the Valkey runtime and its own health tasks.
        dispose: Releasing the database pool.
    """

    drain: float = 5.0
    cancel: float = 1.0
    presence: float = 5.0
    runtime: float = 5.0
    dispose: float = 5.0

    @property
    def total(self) -> float:
        """Worst-case seconds a shutdown can take."""
        return self.drain + self.cancel + self.presence + self.runtime + self.dispose


SHUTDOWN_BUDGET = ShutdownBudget()


def _forget_outcome(task: asyncio.Future[Any]) -> None:
    """Retrieve the result of an abandoned task so asyncio does not warn about it."""
    if not task.cancelled():
        task.exception()


async def _bounded(awaitable: Awaitable[object], seconds: float, what: str) -> None:
    """Run a best-effort step for at most ``seconds``; never raise, never wait longer.

    ``asyncio.wait_for`` is not enough: after the timeout it awaits the
    cancelled task, so a step whose cleanup is slow, or that swallows the
    cancellation, would hold the shutdown past its bound. The step is cancelled
    and abandoned instead.

    Args:
        awaitable: The step.
        seconds: The most it may take.
        what: A short description for the log.
    """
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait({task}, timeout=seconds)
    if task in done:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Shutdown step failed: %s (%s)", what, type(task.exception()).__name__)
        return
    task.cancel()
    task.add_done_callback(_forget_outcome)
    logger.warning("Shutdown step abandoned after %.1fs: %s", seconds, what)


async def _retire_presence(runtime: ValkeyRuntime, worker_id: str) -> None:
    await mark_worker_offline(runtime, worker_class=WorkerClass.SIMILARITY, worker_id=worker_id)
    await prune_all_stale_workers(runtime)


async def load_durable_pause_state(engine: AsyncEngine, worker_id: str, flag: LivePauseFlag) -> None:
    """Adopt the committed pause state at startup, failing closed.

    A read error propagates: a worker that cannot tell whether it was paused
    must not start analysing as if it were not.

    Args:
        engine: Database engine.
        worker_id: This worker's identifier.
        flag: Flag to update.
    """
    async with engine.connect() as connection:
        row = await read_worker_pause_state(connection, WorkerClass.SIMILARITY.value, worker_id)
    if row is None:
        return
    flag.paused = row.paused
    flag.paused_by = row.paused_by
    flag.applied_generation = row.generation
    logger.info("Durable pause state adopted: paused=%s generation=%s", row.paused, row.generation)


async def pause_reconcile_loop(
    engine: AsyncEngine,
    worker_id: str,
    flag: LivePauseFlag,
    *,
    interval_seconds: float,
    stop_event: asyncio.Event,
) -> None:
    """Re-read the durable pause state on an interval, with no Valkey involved.

    Args:
        engine: Database engine.
        worker_id: This worker's identifier.
        flag: Flag to update.
        interval_seconds: Seconds between reads.
        stop_event: Set to request shutdown.
    """
    while not stop_event.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        if stop_event.is_set():
            break
        await reconcile_worker_pause_state(
            engine.connect,
            worker_class=WorkerClass.SIMILARITY.value,
            worker_id=worker_id,
            flag=flag,
            logger=logger,
        )


async def _drain(
    tasks: list[asyncio.Task[None]], stop_event: asyncio.Event, grace: float, cancel_grace: float
) -> BaseException | None:
    """Wait for a stop or an early task end, then let the rest finish or cancel them.

    Returns:
        The exception of a task that ended on its own, if any.
    """
    stopper = asyncio.ensure_future(stop_event.wait())
    try:
        await asyncio.wait({*tasks, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopper.cancel()
    stop_event.set()
    running = [task for task in tasks if not task.done()]
    if running:
        _, overdue = await asyncio.wait(running, timeout=grace)
        for task in overdue:
            task.cancel()
        if overdue:
            # A task that ignores or slowly handles the cancellation is abandoned
            # after the grace; its eventual outcome is retrieved and dropped.
            _, abandoned = await asyncio.wait(overdue, timeout=cancel_grace)
            for task in abandoned:
                task.add_done_callback(_forget_outcome)
    for task in tasks:
        if task.done() and not task.cancelled() and task.exception() is not None:
            return task.exception()
    return None


async def run_similarity_worker(*, budget: ShutdownBudget = SHUTDOWN_BUDGET) -> None:
    """Boot resources, run the loop beside presence and pause tasks, shut down in bounded time.

    Args:
        budget: Bounds of the shutdown steps.

    Raises:
        RuntimeError: If Dolos is unavailable or a task failed.
    """
    worker_id = resolve_worker_id(settings.SIMILARITY_WORKER_ID)
    started_at = datetime.now(UTC)
    logger.info("*" * 80)
    logger.info(r" _____ _           _ _            _ _         ".center(80))
    logger.info(r"/  ___(_)         (_) |          (_) |        ".center(80))
    logger.info(r"\ `--. _ _ __ ___  _| | __ _ _ __ _| |_ _   _ ".center(80))
    logger.info(r" `--. \ | '_ ` _ \| | |/ _` | '__| | __| | | |".center(80))
    logger.info(r"/\__/ / | | | | | | | | (_| | |  | | |_| |_| |".center(80))
    logger.info(r"\____/|_|_| |_| |_|_|_|\__,_|_|  |_|\__|\__, |".center(80))
    logger.info(r"                                         __/ |".center(80))
    logger.info(r"                                        |___/ ".center(80))
    logger.info(" " * 80)
    banner = f"Starting Similarity worker (version {APP_VERSION}, environment {settings.ENVIRONMENT.value})"
    logger.info(banner.center(80, " "))
    logger.info("| Initializing services |".center(80, "-"))
    log_settings(logger, settings)

    heartbeat_file = Path(settings.SIMILARITY_HEARTBEAT_FILE)
    engine: AsyncEngine | None = None
    runtime: ValkeyRuntime | None = None
    failure: BaseException | None = None
    # Everything below is acquired inside this try, so a failure of any startup
    # step -- including the fail-closed pause read -- runs the same cleanup.
    try:
        await wait_for_db(settings.db_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
        await wait_for_valkey(settings.valkey_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
        engine = create_engine(settings.db_url)
        logger.info("- Database connection pool opened")

        dolos_version = await engine_version(settings.SIMILARITY_DOLOS_EXECUTABLE)
        logger.info("- Dolos %s at %s", dolos_version, settings.SIMILARITY_DOLOS_EXECUTABLE)

        runtime = ValkeyRuntime(
            valkey_url=settings.valkey_url,
            healthcheck_interval_s=settings.VALKEY_HEALTHCHECK_INTERVAL_SECONDS,
        )
        await runtime.start()
        logger.info("- Valkey runtime started; worker id: %s", worker_id)

        touch_heartbeat(heartbeat_file)
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _request_shutdown(signame: str) -> None:
            logger.info("Received %s — initiating graceful shutdown", signame)
            stop_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _request_shutdown, sig.name)

        pause_flag = LivePauseFlag()
        await load_durable_pause_state(engine, worker_id, pause_flag)
        runtime_ref = runtime

        async def _announce(source_name: str) -> None:
            await asyncio.wait_for(
                publish_worker_last_job(runtime_ref, worker_class=WorkerClass.SIMILARITY, worker_id=worker_id),
                timeout=VALKEY_CALL_TIMEOUT_SECONDS,
            )

        work = SimilarityLoop(
            build_sources(engine),
            analyze=analyze,
            settings=LoopSettings(
                poll_interval_seconds=settings.SIMILARITY_POLL_INTERVAL_SECONDS,
                analysis_timeout_seconds=settings.SIMILARITY_ANALYSIS_TIMEOUT_SECONDS,
                dolos_executable=settings.SIMILARITY_DOLOS_EXECUTABLE,
            ),
            is_paused=lambda: pause_flag.paused,
            stop_event=stop_event,
            logger=logger,
            on_attempt=_announce,
        )
        coroutines: list[Awaitable[None]] = [
            work.run(),
            heartbeat_loop(
                heartbeat_file,
                interval_seconds=settings.SIMILARITY_HEARTBEAT_INTERVAL_SECONDS,
                stop_event=stop_event,
            ),
            worker_presence_loop(
                runtime,
                worker_class=WorkerClass.SIMILARITY,
                worker_id=worker_id,
                started_at=started_at,
                interval_seconds=settings.SIMILARITY_PRESENCE_INTERVAL_SECONDS,
                ttl_seconds=settings.SIMILARITY_PRESENCE_TTL_SECONDS,
                stop_event=stop_event,
            ),
            pause_reconcile_loop(
                engine,
                worker_id,
                pause_flag,
                interval_seconds=settings.SIMILARITY_PAUSE_RECONCILE_SECONDS,
                stop_event=stop_event,
            ),
        ]
        if settings.WORKER_COMMAND_SECRET:
            coroutines.append(
                worker_command_loop(
                    runtime,
                    engine.connect,
                    worker_class=WorkerClass.SIMILARITY.value,
                    worker_id=worker_id,
                    secret=settings.WORKER_COMMAND_SECRET,
                    poll_seconds=settings.SIMILARITY_WORKER_COMMAND_POLL_SECONDS,
                    freshness_seconds=settings.SIMILARITY_WORKER_COMMAND_FRESHNESS_SECONDS,
                    nonce_ttl_seconds=settings.SIMILARITY_WORKER_COMMAND_NONCE_TTL_SECONDS,
                    flag=pause_flag,
                    stop_event=stop_event,
                    logger=logger,
                )
            )
            logger.info("- Pause/resume command loop started")
        else:
            logger.info("- Signed command loop disabled (NOCA_WORKER_COMMAND_SECRET unset); durable pause still read")

        logger.info("| Similarity worker running |".center(80, "-"))
        tasks = [asyncio.ensure_future(coroutine) for coroutine in coroutines]
        failure = await _drain(tasks, stop_event, budget.drain, budget.cancel)
    finally:
        logger.info("*" * 80)
        remove_heartbeat(heartbeat_file)
        if runtime is not None:
            await _bounded(_retire_presence(runtime, worker_id), budget.presence, "presence retirement")
            await _bounded(runtime.stop(), budget.runtime, "Valkey runtime stop")
        if engine is not None:
            await _bounded(engine.dispose(), budget.dispose, "database pool disposal")
        logger.info("Similarity worker stopped")
    if failure is not None:
        raise RuntimeError("a similarity worker task ended unexpectedly") from failure


def _run_similarity_process() -> None:
    """Worker process body; also the watchfiles hot-reload target."""
    configure_logging(logging_level=settings.resolved_log_level)
    try:
        asyncio.run(run_similarity_worker())
    except Exception:
        logger.exception("Similarity worker failed")
        sys.exit(1)


def main() -> None:
    """Console-script entry point (``noca-similarity``)."""
    runner: Callable[[], None] = _run_similarity_process
    if settings.ENVIRONMENT == Environment.DEVELOPMENT:
        try:
            from watchfiles import run_process
        except ImportError:
            raise RuntimeError(
                "watchfiles is required for similarity worker hot-reload in development. "
                "Install it with: uv sync --extra dev"
            ) from None
        worker_command = shlex.join(
            [
                sys.executable,
                "-c",
                "from similarity.worker import _run_similarity_process; _run_similarity_process()",
            ]
        )
        try:
            run_process("similarity", "shared", target=worker_command, target_type="command")
        except KeyboardInterrupt:
            logger.info("Development reload supervisor stopped")
    else:
        runner()


if __name__ == "__main__":
    main()
