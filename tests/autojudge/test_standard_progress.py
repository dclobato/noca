#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Queue-ownership renewal by the standard judge, against a real Valkey (#349)."""

from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_interactive_progress import INFLIGHT, JID, LOCK, PENDING, TIMES, TOKEN, _seed, clock  # noqa: F401

from autojudge import queue_ops, reaper
from autojudge.queue_ops import Valkey_Client
from autojudge.standard_case_attempts import CaseContainer, run_standard_case
from autojudge.types import JudgmentOwnershipLost, RepetitionCaseResult
from shared.enumerations import Verdict


def _accepted() -> RepetitionCaseResult:
    return RepetitionCaseResult(
        verdict=Verdict.AC,
        total_wall_time_ms=10,
        peak_memory_kb=64,
        peak_output_bytes=1,
        peak_pids=1,
        exit_code=0,
        exit_signal=None,
        stdout_excerpt=b"",
        stderr_excerpt=b"",
        runs=1,
    )


async def _cases(valkey_client: Valkey_Client, count: int, runner: Any) -> None:
    container = CaseContainer(AsyncMock(), "python3", "container-1")
    progress = partial(queue_ops.refresh_job_progress, valkey_client, job_id=JID, lock_token=TOKEN)
    for ordinal in range(1, count + 1):
        await run_standard_case(
            ordinal=ordinal,
            container=container,
            run_repetitions=runner,
            dispatch_id=None,
            record_attempt=None,
            on_progress=progress,
            log_label="judging submission",
            log_context={},
        )


async def test_a_long_standard_judgment_outlives_the_reaper_threshold(
    valkey_client: Valkey_Client,
    clock: SimpleNamespace,  # noqa: F811
) -> None:
    """60 cases of 20 s each run for 20 minutes, four times the 5-minute threshold."""
    await _seed(valkey_client, clock.now)
    started = clock.now

    async def run(*, container_id: str) -> RepetitionCaseResult:
        clock.now += 20
        assert await reaper._reaper_cycle(valkey_client) == (0, 0, 0)
        return _accepted()

    await _cases(valkey_client, 60, run)

    assert clock.now - started == 1200
    assert await valkey_client.zscore(TIMES, JID) == clock.now - 20
    assert await valkey_client.ttl(LOCK) > queue_ops.settings.REAPER_STALE_THRESHOLD_MINUTES * 60
    assert await valkey_client.lrange(PENDING, 0, -1) == []
    assert await valkey_client.lrange(INFLIGHT, 0, -1) == [JID]


async def test_a_stalled_standard_case_is_still_recovered(
    valkey_client: Valkey_Client,
    clock: SimpleNamespace,  # noqa: F811
) -> None:
    """One case that never returns progress loses the judgment; the next case cannot start."""
    await _seed(valkey_client, clock.now)
    calls: list[int] = []

    async def run(*, container_id: str) -> RepetitionCaseResult:
        calls.append(1)
        if len(calls) == 1:
            clock.now += 301
            assert await reaper._reaper_cycle(valkey_client) == (1, 0, 0)
        return _accepted()

    with pytest.raises(JudgmentOwnershipLost):
        await _cases(valkey_client, 3, run)

    assert len(calls) == 1
    assert await valkey_client.lrange(PENDING, 0, -1) == [JID]
