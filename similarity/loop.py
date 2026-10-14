#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The polling loop that drives sources through the engine, one grouper at a time.

The loop is neutral: it knows the source protocol and the engine contract and
nothing else. Each pass selects again, loads, analyses and publishes exactly
once; a ``PendingGrouper`` is never reused, so a retry always starts from a new
selection. Work is found only by asking the sources, never from a message.

Outcomes, and what the loop does with each:

* published (``True``): the grouper is no longer due; select again at once.
* stale (``False``): nothing stored and no failure published; the grouper is
  held for one poll interval so the ones behind it are served.
* a ``SimilarityEngineError``: published as a failed run, which is final, except
  ``DolosUnavailableError``, a property of the deployment rather than of the
  grouper, which is an infrastructure fault like any other.
* ``InvalidAnalysisResultError``: logged, not recorded as a failed run, and the
  grouper is held for a doubling time so it is retried but never in a tight loop.
* any other exception (database, network): nothing was published; wait one
  poll interval and select again.

Logs carry source name, grouper id, counts, durations and error classes. They
never carry source code, participant ids or a message of a non-engine error.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass

from similarity.cooldown import Cooldown
from similarity.engine import AnalysisResult, DolosUnavailableError, SimilarityEngineError, SourceRecord
from similarity.sources import InvalidAnalysisResultError, PendingGrouper, SimilaritySource

#: Seconds between two checks of the pause flag while paused.
PAUSED_RECHECK_SECONDS = 1.0

Analyze = Callable[..., Awaitable[AnalysisResult]]
AttemptStarted = Callable[[str], Awaitable[None]]


class Step(enum.Enum):
    """What one pass of the loop did."""

    WORKED = "worked"
    IDLE = "idle"
    PAUSED = "paused"
    BACKOFF = "backoff"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class LoopSettings:
    """Operational knobs of the loop.

    Attributes:
        poll_interval_seconds: Wait when nothing is due, after an
            infrastructure error, and the first hold of a stale grouper.
        analysis_timeout_seconds: Limit of one Dolos run, passed to the engine.
        dolos_executable: Name or path of the Dolos executable.
    """

    poll_interval_seconds: float
    analysis_timeout_seconds: float
    dolos_executable: str = "dolos"


class SimilarityLoop:
    """Select, load, analyse and publish due groupers until stopped."""

    def __init__(
        self,
        sources: Sequence[SimilaritySource],
        *,
        analyze: Analyze,
        settings: LoopSettings,
        is_paused: Callable[[], bool],
        stop_event: asyncio.Event,
        logger: logging.Logger,
        on_attempt: AttemptStarted | None = None,
        cooldown: Cooldown | None = None,
    ) -> None:
        """Create the loop.

        Args:
            sources: The registered sources, in registration order.
            analyze: The engine entry point, ``similarity.engine.analyze``.
            settings: The loop's operational knobs.
            is_paused: Returns True while new analyses must not be started.
            stop_event: Set to ask the loop to finish; an attempt in progress
                is cancelled and publishes nothing.
            logger: Logger for the loop's lines.
            on_attempt: Awaited with the source name just before an attempt
                starts, for presence publication. A failure is only logged.
            cooldown: Hold registry; a fresh one is created when omitted.
        """
        self._sources = tuple(sources)
        self._analyze = analyze
        self._settings = settings
        self._is_paused = is_paused
        self._stop = stop_event
        self._logger = logger
        self._on_attempt = on_attempt
        self._cooldown = cooldown or Cooldown(settings.poll_interval_seconds)
        self._cursor = 0

    @staticmethod
    def _key(source: SimilaritySource, grouper_id: str) -> str:
        return f"{source.name}\x00{grouper_id}"

    async def run(self) -> None:
        """Process due groupers until the stop event is set."""
        self._logger.info(
            "similarity.loop.started sources=%s poll=%.0fs",
            ",".join(source.name for source in self._sources),
            self._settings.poll_interval_seconds,
        )
        while not self._stop.is_set():
            step = await self.step()
            if step is Step.STOPPED:
                break
            if step is Step.PAUSED:
                await self._wait(PAUSED_RECHECK_SECONDS)
            elif step in (Step.IDLE, Step.BACKOFF):
                await self._wait(self._settings.poll_interval_seconds)
        self._logger.info("similarity.loop.stopped")

    async def _wait(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)

    async def step(self) -> Step:
        """Run one pass: at most one grouper is analysed and published.

        Returns:
            What the pass did, so the caller knows whether to wait.
        """
        if self._stop.is_set():
            return Step.STOPPED
        if self._is_paused():
            return Step.PAUSED
        try:
            due = await self._next_due()
        except Exception as exc:
            self._logger.warning("similarity.loop.select_failed error=%s", type(exc).__name__)
            return Step.BACKOFF
        if due is None:
            return Step.IDLE
        source, pending = due
        await self._announce(source)
        # An attempt counts as started once it is loaded: a pause or a stop
        # adopted while selecting or announcing must not start one.
        if self._stop.is_set():
            return Step.STOPPED
        if self._is_paused():
            return Step.PAUSED
        return await self._run_attempt(source, pending)

    async def _announce(self, source: SimilaritySource) -> None:
        if self._on_attempt is None:
            return
        try:
            await self._on_attempt(source.name)
        except Exception as exc:
            self._logger.warning("similarity.loop.presence_failed error=%s", type(exc).__name__)

    async def _next_due(self) -> tuple[SimilaritySource, PendingGrouper] | None:
        """Return the first due grouper that is not held, rotating over sources."""
        count = len(self._sources)
        for offset in range(count):
            index = (self._cursor + offset) % count
            source = self._sources[index]
            held = self._cooldown.count_with_prefix(f"{source.name}\x00")
            for pending in await source.select_pending(1 + held):
                if not self._cooldown.is_cooling(self._key(source, pending.grouper_id)):
                    self._cursor = (index + 1) % count
                    return source, pending
        return None

    async def _run_attempt(self, source: SimilaritySource, pending: PendingGrouper) -> Step:
        """Run one attempt as a task so a stop can cancel it."""
        started = time.monotonic()
        task = asyncio.ensure_future(self._attempt(source, pending))
        stopper = asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                self._logger.info("similarity.loop.cancelled source=%s grouper=%s", source.name, pending.grouper_id)
                return Step.STOPPED
            try:
                return task.result()
            except InvalidAnalysisResultError:
                delay = self._cooldown.hold(self._key(source, pending.grouper_id))
                self._logger.error(
                    "similarity.loop.invalid_result source=%s grouper=%s retry_in=%.0fs",
                    source.name,
                    pending.grouper_id,
                    delay,
                )
                return Step.WORKED
            except DolosUnavailableError as exc:
                self._logger.error("similarity.loop.dolos_unavailable source=%s detail=%s", source.name, exc)
                return Step.BACKOFF
            except Exception as exc:
                self._logger.warning(
                    "similarity.loop.attempt_failed source=%s grouper=%s error=%s after=%.1fs",
                    source.name,
                    pending.grouper_id,
                    type(exc).__name__,
                    time.monotonic() - started,
                )
                return Step.BACKOFF
        finally:
            stopper.cancel()
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _attempt(self, source: SimilaritySource, pending: PendingGrouper) -> Step:
        """Load, analyse and publish one selection exactly once."""
        started = time.monotonic()
        records = list(await source.load(pending))
        problems = _distinct_problems(records)
        try:
            result = await self._analyze(
                records,
                timeout_seconds=self._settings.analysis_timeout_seconds,
                dolos_executable=self._settings.dolos_executable,
            )
        except DolosUnavailableError:
            raise
        except SimilarityEngineError as error:
            stored = await source.publish_failure(pending, error)
            self._log_outcome(source, pending, started, len(records), problems, 0, "failed" if stored else "stale")
            self._after_publish(source, pending, stored)
            return Step.WORKED
        stored = await source.publish_result(pending, result)
        self._log_outcome(
            source, pending, started, len(records), problems, len(result.pairs), "published" if stored else "stale"
        )
        self._after_publish(source, pending, stored)
        return Step.WORKED

    def _after_publish(self, source: SimilaritySource, pending: PendingGrouper, stored: bool) -> None:
        key = self._key(source, pending.grouper_id)
        if stored:
            self._cooldown.release(key)
        else:
            self._cooldown.hold(key, escalate=False)

    def _log_outcome(
        self,
        source: SimilaritySource,
        pending: PendingGrouper,
        started: float,
        records: int,
        problems: int,
        pairs: int,
        outcome: str,
    ) -> None:
        self._logger.info(
            "similarity.loop.%s source=%s grouper=%s duration=%.1fs records=%d problems=%d pairs=%d",
            outcome,
            source.name,
            pending.grouper_id,
            time.monotonic() - started,
            records,
            problems,
            pairs,
        )


def _distinct_problems(records: Iterable[SourceRecord]) -> int:
    return len({record.problem_id for record in records})
