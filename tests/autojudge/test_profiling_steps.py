#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Profiling's sandbox retry never leaks or double-releases a container."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from autojudge import profiling_steps
from autojudge.standard_case_attempts import CaseContainer
from autojudge.types import ProblemLimits, QueuedProfilingRun, RecoverableIsolateError, RepetitionCaseResult
from shared.enumerations import Verdict

pytestmark = pytest.mark.asyncio

_RUN = QueuedProfilingRun("profiling-1", "contest-1", "problem-1", "python3", "print(1)", 1.5)
_LIMITS = ProblemLimits(time_limit_ms=1000, memory_limit_kb=65536, pids_limit=16, output_limit_in_bytes=4096)


def _pool() -> AsyncMock:
    pool = AsyncMock()
    pool.acquire = AsyncMock(return_value="fresh")
    pool.release = AsyncMock()
    return pool


async def _run_case(container: CaseContainer, pool: AsyncMock) -> RepetitionCaseResult:
    return await profiling_steps.run_profiling_case_with_retry(
        container=container,
        profiling_run=_RUN,
        ordinal=1,
        language=Mock(),
        limits=_LIMITS,
        artifact_data=b"a",
        input_data=b"i",
        expected_output=b"o",
        per_run_ceiling_ms=1000,
        pool_manager=pool,
        docker_client=Mock(),
        executor=Mock(),
    )


async def _release_like_the_job(container: CaseContainer, pool: AsyncMock) -> None:
    """What ``process_profiling_job`` does in its ``finally``."""
    if container.container_id is not None:
        await pool.release(container.container_id)


@pytest.mark.parametrize("retry_failure", [RuntimeError("retry exploded"), asyncio.CancelledError()])
async def test_a_failed_or_cancelled_retry_releases_each_container_once(
    monkeypatch: pytest.MonkeyPatch, retry_failure: BaseException
) -> None:
    attempts = iter([RecoverableIsolateError("container gone"), retry_failure])

    async def run(**kwargs: Any) -> RepetitionCaseResult:
        raise next(attempts)

    monkeypatch.setattr(profiling_steps, "_run_repeated_test_case", run)
    pool = _pool()
    container = CaseContainer(pool, "python3", container_id="old")

    with pytest.raises(type(retry_failure)):
        await _run_case(container, pool)
    await _release_like_the_job(container, pool)

    assert [call.args[0] for call in pool.release.await_args_list] == ["old", "fresh"]


async def test_a_successful_retry_leaves_the_fresh_container_held(monkeypatch: pytest.MonkeyPatch) -> None:
    result = RepetitionCaseResult(Verdict.AC, 1, 1, 1, 1, 0, None, b"", b"", runs=1)
    attempts = iter([RecoverableIsolateError("container gone"), result])

    async def run(**kwargs: Any) -> RepetitionCaseResult:
        outcome = next(attempts)
        if isinstance(outcome, BaseException):
            raise outcome
        assert kwargs["container_id"] == "fresh"
        return outcome

    monkeypatch.setattr(profiling_steps, "_run_repeated_test_case", run)
    pool = _pool()
    container = CaseContainer(pool, "python3", container_id="old")

    assert await _run_case(container, pool) is result
    await _release_like_the_job(container, pool)

    assert container.container_id == "fresh"
    assert [call.args[0] for call in pool.release.await_args_list] == ["old", "fresh"]


async def test_a_failed_fresh_acquire_leaves_nothing_to_release_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run(**kwargs: Any) -> RepetitionCaseResult:
        raise RecoverableIsolateError("container gone")

    monkeypatch.setattr(profiling_steps, "_run_repeated_test_case", run)
    pool = _pool()
    pool.acquire.side_effect = RuntimeError("pool exhausted")
    container = CaseContainer(pool, "python3", container_id="old")

    with pytest.raises(RuntimeError, match="pool exhausted"):
        await _run_case(container, pool)
    await _release_like_the_job(container, pool)

    assert [call.args[0] for call in pool.release.await_args_list] == ["old"]
