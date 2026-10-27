#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Task-local timing instrumentation for the isolated interactive benchmark."""

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from unittest.mock import patch

from autojudge import custom_validator_submission as submission
from autojudge import interactive_runner as runner
from autojudge.pool import PoolManager

evaluation: ContextVar[dict[str, Any]] = ContextVar("benchmark_evaluation")
case: ContextVar[dict[str, Any]] = ContextVar("benchmark_case")


class TimedPool(PoolManager):
    """Record resource acquisition and disposal without changing pool behavior."""

    async def acquire(self, language_id: str) -> str:
        """Time the real pool acquisition, including on-demand container creation."""
        started = time.perf_counter()
        try:
            return await super().acquire(language_id)
        finally:
            row = evaluation.get()
            row["pool_acquire_s"] += time.perf_counter() - started

    async def release(self, container_id: str, language_id: str | None = None) -> None:
        """Time destruction of the evaluation's own containers."""
        started = time.perf_counter()
        try:
            await super().release(container_id, language_id)
        finally:
            row = evaluation.get()
            row["container_disposal_s"] += time.perf_counter() - started


class MemorySink:
    """Collect diagnostic summaries without database or transcript persistence."""

    async def insert_interactive_attempt(self, **kwargs: Any) -> None:
        """Attach the case identity and measured result to the last timing row."""
        started = time.perf_counter()
        result = kwargs["result"]
        row = evaluation.get()
        if not row["cases"] or "ordinal" in row["cases"][-1]:
            # Pool/setup failures can occur before the timed case function runs.
            row["cases"].append(dict(case_s=None, preparation_s=None, bridge_s=None, finalization_s=None))
        measured = row["cases"][-1]
        measured.update(
            ordinal=kwargs["test_case_ordinal"],
            attempt=kwargs["attempt_number"],
            verdict=result.classification.verdict,
            crash_reason=result.crash_reason,
            wall_time_ms=result.wall_time_ms,
            contestant_output_bytes=result.contestant_output_bytes,
        )
        row["memory_sink_s"] += time.perf_counter() - started
        if len(row["cases"]) % 25 == 0:
            print(
                json.dumps({"solution": row["solution"], "slot": row["slot"], "attempts_recorded": len(row["cases"])}),
                flush=True,
            )


@contextmanager
def instrument() -> Iterator[None]:
    """Time preparation, the bridge, and finalization in the existing pipeline."""
    original_case = runner.run_docker_interaction
    original_bridge = runner.run_interaction
    original_prepare = runner.prepare_interactive_containers

    async def timed_case(**kwargs: Any) -> runner.InteractiveAttemptResult:
        started = time.perf_counter()
        row: dict[str, Any] = {"started": started, "bridge_s": None}
        token = case.set(row)
        try:
            return await original_case(**kwargs)
        finally:
            finished = time.perf_counter()
            row["case_s"] = finished - started
            if "bridge_finished" in row:
                row["finalization_s"] = finished - row.pop("bridge_finished")
            row.pop("started")
            evaluation.get()["cases"].append(row)
            case.reset(token)

    async def timed_bridge(*args: Any, **kwargs: Any) -> runner.InteractiveAttemptResult:
        row = case.get()
        started = time.perf_counter()
        row["preparation_s"] = started - row["started"]
        try:
            return await original_bridge(*args, **kwargs)
        finally:
            finished = time.perf_counter()
            row["bridge_s"] = finished - started
            row["bridge_finished"] = finished

    async def timed_prepare(**kwargs: Any) -> None:
        started = time.perf_counter()
        try:
            await original_prepare(**kwargs)
        finally:
            evaluation.get()["artifact_prepare_s"] += time.perf_counter() - started

    with (
        patch.object(submission, "run_docker_interaction", timed_case),
        patch.object(runner, "run_interaction", timed_bridge),
        patch.object(submission, "prepare_interactive_containers", timed_prepare),
    ):
        yield
