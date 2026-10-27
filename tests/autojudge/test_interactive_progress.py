#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Progress renewals against real Valkey and the interactive replay loop."""

import asyncio
import time
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_custom_validator_submission import _result, _run

from autojudge import custom_validator_submission as service
from autojudge import queue_ops, reaper
from autojudge.queue_ops import Valkey_Client
from autojudge.types import JudgmentOwnershipLost, QueueEntry
from shared.enumerations import CustomValidatorCrashReason, Verdict

JID = "judgment"
TOKEN = "worker:attempt-1"
LOCK = f"judge:lock:{JID}"
HASH = f"judge:job:{JID}"
TIMES = "judge:queue:inflight:times"
INFLIGHT = "judge:queue:inflight"
PENDING = "judge:queue:pending"


async def _seed(client: Valkey_Client, now: float) -> None:
    """Seed a dispatched attempt with a lock about to expire."""
    await client.rpush(INFLIGHT, JID)
    await client.zadd(TIMES, {JID: now})
    await client.hset(HASH, mapping={"job_kind": "arena_submission", "requeue_count": "0"})
    await client.set(LOCK, TOKEN, ex=5)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Advance queue timestamps without sleeping or changing Valkey's clock."""
    current = SimpleNamespace(now=time.time())
    simulated_time = SimpleNamespace(time=lambda: current.now)
    monkeypatch.setattr(queue_ops, "time", simulated_time)
    monkeypatch.setattr(reaper, "time", simulated_time)
    monkeypatch.setattr(reaper.settings, "REAPER_STALE_THRESHOLD_MINUTES", 5.0)
    monkeypatch.setattr(reaper.settings, "CUSTOM_VALIDATOR_WATCHDOG_SECONDS", 60)
    return current


async def test_133_case_evaluation_outlives_reaper_threshold(
    valkey_client: Valkey_Client, clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case progress keeps a 22-minute evaluation active and renews its lock."""
    await _seed(valkey_client, clock.now)
    started = clock.now

    async def interact(**kwargs: Any) -> service.InteractiveAttemptResult:
        clock.now += 10
        assert await reaper._reaper_cycle(valkey_client) == (0, 0, 0)
        return _result(Verdict.AC)

    monkeypatch.setattr(service, "run_docker_interaction", AsyncMock(side_effect=interact))
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    db, pool = AsyncMock(), AsyncMock()
    pool.acquire.side_effect = ["contestant", "validator"]
    result, _ = await _run(
        pool=pool,
        db=db,
        test_cases=[(ordinal, b"input") for ordinal in range(1, 134)],
        on_progress=partial(queue_ops.refresh_job_progress, valkey_client, job_id=JID, lock_token=TOKEN),
    )

    assert result.classification.verdict == Verdict.AC
    assert clock.now - started == 1330
    assert db.insert_interactive_attempt.await_count == 133
    assert await valkey_client.zscore(TIMES, JID) == clock.now
    assert await valkey_client.ttl(LOCK) > queue_ops.settings.REAPER_STALE_THRESHOLD_MINUTES * 60
    assert await valkey_client.lrange(PENDING, 0, -1) == []


@pytest.mark.parametrize("lock_present", [True, False])
async def test_stalled_or_dead_attempt_is_recovered(
    valkey_client: Valkey_Client, clock: SimpleNamespace, lock_present: bool
) -> None:
    """A process or lock still being alive does not replace actual progress."""
    await _seed(valkey_client, clock.now)
    if not lock_present:
        await valkey_client.delete(LOCK)
    clock.now += 301

    assert await reaper._reaper_cycle(valkey_client) == (1, 0, 0)
    with pytest.raises(JudgmentOwnershipLost):
        await queue_ops.refresh_job_progress(valkey_client, job_id=JID, lock_token=TOKEN)
    assert await valkey_client.lrange(PENDING, 0, -1) == [JID]
    assert await valkey_client.zscore(TIMES, JID) is None
    assert await valkey_client.get(LOCK) is None


async def test_old_attempt_cannot_renew_replacement(valkey_client: Valkey_Client, clock: SimpleNamespace) -> None:
    """Even the same worker's old token cannot extend its replacement's lease."""
    await _seed(valkey_client, clock.now)
    await valkey_client.set(LOCK, "worker:attempt-2", ex=5)
    previous_score = await valkey_client.zscore(TIMES, JID)
    clock.now += 10
    with pytest.raises(JudgmentOwnershipLost):
        await queue_ops.refresh_job_progress(valkey_client, job_id=JID, lock_token=TOKEN)
    assert await valkey_client.get(LOCK) == "worker:attempt-2"
    assert await valkey_client.ttl(LOCK) <= 5
    assert await valkey_client.zscore(TIMES, JID) == previous_score


async def test_progress_wins_race_with_stale_candidate(
    valkey_client: Valkey_Client, clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reaper rechecks an actual progress renewal after candidate discovery."""
    await _seed(valkey_client, clock.now - 301)
    original = reaper.reap_stale_job

    async def refresh_then_reap(*args: Any, **kwargs: Any) -> tuple[queue_ops.ReaperOutcome, str, int]:
        await queue_ops.refresh_job_progress(valkey_client, job_id=JID, lock_token=TOKEN)
        return await original(*args, **kwargs)

    monkeypatch.setattr(reaper, "reap_stale_job", refresh_then_reap)
    assert await reaper._reaper_cycle(valkey_client) == (0, 0, 0)
    assert await valkey_client.get(LOCK) == TOKEN
    assert await valkey_client.lrange(INFLIGHT, 0, -1) == [JID]


async def test_reaper_and_progress_transition_are_atomic(valkey_client: Valkey_Client, clock: SimpleNamespace) -> None:
    """Concurrent recovery and renewal produce exactly one valid owner state."""
    await _seed(valkey_client, clock.now - 301)
    renewal, recovery = await asyncio.gather(
        queue_ops.refresh_job_progress(valkey_client, job_id=JID, lock_token=TOKEN),
        reaper._reaper_cycle(valkey_client),
        return_exceptions=True,
    )
    if isinstance(renewal, JudgmentOwnershipLost):
        assert recovery == (1, 0, 0)
        assert await valkey_client.get(LOCK) is None
        assert await valkey_client.zscore(TIMES, JID) is None
        assert await valkey_client.lrange(PENDING, 0, -1) == [JID]
    else:
        assert renewal is None
        assert recovery == (0, 0, 0)
        assert await valkey_client.get(LOCK) == TOKEN
        assert await valkey_client.zscore(TIMES, JID) == clock.now
        assert await valkey_client.lrange(PENDING, 0, -1) == []


@pytest.mark.parametrize("fail_on", [1, 2, 3])
async def test_lost_ownership_stops_cases_and_retries(monkeypatch: pytest.MonkeyPatch, fail_on: int) -> None:
    """Renewal failures propagate instead of becoming a validator crash or retry."""
    run = AsyncMock(return_value=_result(None, retryable=True, crash=CustomValidatorCrashReason.SIGNAL))
    monkeypatch.setattr(service, "run_docker_interaction", run)
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    progress = AsyncMock(side_effect=[None] * (fail_on - 1) + [JudgmentOwnershipLost("replaced")])
    pool, db = AsyncMock(), AsyncMock()
    pool.acquire.side_effect = ["contestant", "validator"]

    with pytest.raises(JudgmentOwnershipLost):
        await _run(pool=pool, db=db, test_cases=[(1, b"a"), (2, b"b")], on_progress=progress)
    assert run.await_count == (0 if fail_on == 1 else 1)
    assert db.insert_interactive_attempt.await_count == run.await_count
    assert pool.release.await_count == (0 if fail_on == 1 else 2)


@pytest.mark.parametrize("missing_key", [LOCK, HASH, INFLIGHT])
async def test_missing_state_is_never_resurrected(
    valkey_client: Valkey_Client, clock: SimpleNamespace, missing_key: str
) -> None:
    """An expired lock or removed queue state cannot be rebuilt by progress."""
    await _seed(valkey_client, clock.now)
    await valkey_client.delete(missing_key)
    previous_score = await valkey_client.zscore(TIMES, JID)
    clock.now += 10

    with pytest.raises(JudgmentOwnershipLost):
        await queue_ops.refresh_job_progress(valkey_client, job_id=JID, lock_token=TOKEN)
    assert not await valkey_client.exists(missing_key)
    assert await valkey_client.zscore(TIMES, JID) == previous_score
    assert await valkey_client.ttl(LOCK) <= 5


async def test_a_reaper_requeue_tells_the_next_dispatch_when_it_reentered_the_queue(
    valkey_client: Valkey_Client, clock: SimpleNamespace
) -> None:
    """The next dispatch can split its queue time from the abandoned attempt's run (#339)."""
    await _seed(valkey_client, clock.now)
    assert await queue_ops.read_queue_entry(valkey_client, JID) == QueueEntry()

    clock.now += 301
    assert await reaper._reaper_cycle(valkey_client) == (1, 0, 0)

    entry = await queue_ops.read_queue_entry(valkey_client, JID)
    assert entry.requeue_count == 1
    assert entry.requeued_at == datetime.fromtimestamp(clock.now, UTC)


async def test_an_unreadable_job_hash_never_blocks_a_dispatch(valkey_client: Valkey_Client) -> None:
    await valkey_client.set(HASH, "not a hash")

    assert await queue_ops.read_queue_entry(valkey_client, JID) == QueueEntry()
