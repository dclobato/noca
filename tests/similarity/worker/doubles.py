#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Controlled sources and engines for the worker tests.

``ScriptedSource`` is as strict as the real Arena source about the calling
contract: a pending grouper may be loaded once, a publication needs its own
load, and a second publication is stale.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from similarity.engine import AnalysisResult, EngineInfo, PairScore, SimilarityEngineError, SourceRecord
from similarity.sources import InvalidAnalysisResultError, PendingGrouper

ENGINE = EngineInfo(dolos_version="2.9.3", adapter_version=1, parameters={"k": "23"})


def record(
    grouper: str, participant: str, submission: str, *, problem: str = "p1", code: str = "x = 1"
) -> SourceRecord:
    """Build one neutral record in a supported language."""
    return SourceRecord(
        grouper_id=grouper,
        participant_id=participant,
        problem_id=problem,
        language_id="python3",
        submission_id=submission,
        source_code=code,
    )


def result_for(grouper: str, *, score: float = 0.9) -> AnalysisResult:
    """A one-pair result for a grouper."""
    pair = PairScore(
        grouper_id=grouper,
        problem_id="p1",
        participant_low="a",
        participant_high="b",
        score=score,
        submission_low=f"{grouper}-a",
        submission_high=f"{grouper}-b",
        language_id="python3",
    )
    return AnalysisResult(pairs=(pair,), uncomparable_submission_ids=(), unsupported_submission_ids=(), engine=ENGINE)


class ScriptedSource:
    """An in-memory source that follows the real source's calling contract."""

    def __init__(self, due: Sequence[str], *, name: str = "scripted", always_due: bool = False) -> None:
        self.name = name
        self.due = list(due)
        self.always_due = always_due
        self.generation = 0
        self.outcomes: dict[str, list[str]] = {}
        self.events: list[tuple[str, str]] = []
        self.published: list[str] = []
        self.failed: list[str] = []
        self.select_hook: Any = None
        self.select_error: Exception | None = None
        self._loads: dict[str, PendingGrouper] = {}
        self._used: set[PendingGrouper] = set()

    def script(self, grouper: str, *outcomes: str) -> None:
        """Queue publish outcomes for a grouper: ``ok``, ``stale``, ``invalid`` or ``db``."""
        self.outcomes[grouper] = list(outcomes)

    def _next_outcome(self, grouper: str) -> str:
        queue = self.outcomes.get(grouper)
        return queue.pop(0) if queue else "ok"

    async def select_pending(self, limit: int) -> list[PendingGrouper]:
        self.events.append(("select", str(limit)))
        if self.select_hook is not None:
            await self.select_hook()
        if self.select_error is not None:
            raise self.select_error
        self.generation += 1
        return [PendingGrouper(grouper_id=item, generation=f"g{self.generation}") for item in self.due][:limit]

    async def load(self, pending: PendingGrouper) -> list[SourceRecord]:
        if self._loads.get(pending.grouper_id) == pending and pending not in self._used:
            raise AssertionError("a pending grouper was loaded twice")
        self.events.append(("load", pending.grouper_id))
        self._loads[pending.grouper_id] = pending
        return [
            record(pending.grouper_id, "a", f"{pending.grouper_id}-a"),
            record(pending.grouper_id, "b", f"{pending.grouper_id}-b"),
        ]

    def _take(self, pending: PendingGrouper) -> bool:
        if self._loads.get(pending.grouper_id) != pending or pending in self._used:
            return False
        self._used.add(pending)
        return True

    async def publish_result(self, pending: PendingGrouper, result: AnalysisResult) -> bool:
        self.events.append(("publish", pending.grouper_id))
        if not self._take(pending):
            return False
        outcome = self._next_outcome(pending.grouper_id)
        if outcome == "invalid":
            raise InvalidAnalysisResultError("contract breach")
        if outcome == "db":
            raise ConnectionError("database unavailable")
        if outcome == "stale":
            return False
        self.published.append(pending.grouper_id)
        if not self.always_due and pending.grouper_id in self.due:
            self.due.remove(pending.grouper_id)
        return True

    async def publish_failure(self, pending: PendingGrouper, error: SimilarityEngineError) -> bool:
        self.events.append(("failure", pending.grouper_id))
        if not self._take(pending):
            return False
        self.failed.append(pending.grouper_id)
        if pending.grouper_id in self.due:
            self.due.remove(pending.grouper_id)
        return True


class ScriptedEngine:
    """An ``analyze`` replacement that records calls and follows per-grouper scripts."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.errors: dict[str, BaseException] = {}
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()
        self.cancelled = False
        self.running = 0
        self.max_running = 0

    async def __call__(self, records: Sequence[SourceRecord], **kwargs: Any) -> AnalysisResult:
        grouper = records[0].grouper_id if records else "empty"
        self.calls.append(grouper)
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        self.started.set()
        try:
            if self.gate is not None:
                await self.gate.wait()
            if grouper in self.errors:
                raise self.errors[grouper]
            return result_for(grouper)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.running -= 1
