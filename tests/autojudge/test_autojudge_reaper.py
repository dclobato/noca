"""
Tests for autojudge.reaper — stale in-flight job recovery.

Uses real Valkey (via ``valkey_client`` fixture from conftest.py).
Skipped automatically if Valkey is unavailable.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from autojudge.reaper import _reaper_cycle, reaper_loop

# Queue key constants (matching autojudge.config properties)
INFLIGHT_KEY = "judge:queue:inflight"
INFLIGHT_TIMES_KEY = "judge:queue:inflight:times"
PENDING_KEY = "judge:queue:pending"
PROFILING_KEY = "judge:queue:profiling"
JOB_HASH_PREFIX = "judge:job"


@pytest.fixture(autouse=True)
def _patch_reaper_settings(monkeypatch):
    """Ensure the reaper sees consistent settings regardless of field-name casing."""
    from autojudge import reaper as _mod

    class _ReaperSettings:
        REAPER_INTERVAL_S = 0.2
        REAPER_STALE_THRESHOLD_MINUTES = 0.0  # everything is stale immediately
        PROFILING_REAPER_STALE_THRESHOLD_MINUTES = 0.0
        REAPER_MAX_REQUEUE_COUNT = 3
        queue_inflight_times_key = INFLIGHT_TIMES_KEY
        queue_inflight_key = INFLIGHT_KEY
        queue_pending_key = PENDING_KEY
        queue_profiling_key = PROFILING_KEY
        queue_job_hash_prefix = JOB_HASH_PREFIX

    monkeypatch.setattr(_mod, "settings", _ReaperSettings())


# ---------------------------------------------------------------------------
# Tests — _reaper_cycle
# ---------------------------------------------------------------------------


async def test_stale_job_requeued_to_pending(valkey_client):
    """Stale job with requeue_count < max is moved back to pending."""
    jid = "judgment-stale-1"
    job_key = f"{JOB_HASH_PREFIX}:{jid}"

    # Seed: job in inflight with old timestamp, hash with requeue_count=0
    old_ts = time.time() - 600  # 10 min ago
    await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: old_ts})
    await valkey_client.rpush(INFLIGHT_KEY, jid)
    await valkey_client.hset(job_key, mapping={"requeue_count": "0", "judgment_id": jid})

    requeued, dropped, already_done = await _reaper_cycle(valkey_client)

    assert requeued == 1
    assert dropped == 0
    assert already_done == 0

    # Job should be in pending queue
    pending = await valkey_client.lrange(PENDING_KEY, 0, -1)
    assert jid in pending

    # Inflight list cleaned
    inflight = await valkey_client.lrange(INFLIGHT_KEY, 0, -1)
    assert jid not in inflight

    # Inflight times cleaned
    inflight_times = await valkey_client.zrange(INFLIGHT_TIMES_KEY, 0, -1)
    assert jid not in inflight_times

    # requeue_count incremented
    new_count = await valkey_client.hget(job_key, "requeue_count")
    assert new_count in (b"1", "1")


async def test_stale_job_hash_gone_is_noop(valkey_client):
    """If job hash is already gone, just clean up inflight entries."""
    jid = "judgment-gone-1"

    old_ts = time.time() - 600
    await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: old_ts})
    await valkey_client.rpush(INFLIGHT_KEY, jid)
    # No job hash — simulates normal completion that cleaned up

    requeued, dropped, already_done = await _reaper_cycle(valkey_client)

    assert requeued == 0
    assert dropped == 0
    assert already_done == 1

    # Inflight cleaned
    inflight = await valkey_client.lrange(INFLIGHT_KEY, 0, -1)
    assert jid not in inflight

    inflight_times = await valkey_client.zrange(INFLIGHT_TIMES_KEY, 0, -1)
    assert jid not in inflight_times

    # Nothing pushed to pending
    pending = await valkey_client.lrange(PENDING_KEY, 0, -1)
    assert jid not in pending


async def test_retry_exhaustion_marks_dropped(valkey_client):
    """A Web submission at max requeue count is tombstoned with its dropped claim token."""
    jid = "judgment-exhausted-1"
    job_key = f"{JOB_HASH_PREFIX}:{jid}"

    old_ts = time.time() - 600
    await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: old_ts})
    await valkey_client.rpush(INFLIGHT_KEY, jid)
    await valkey_client.set(f"judge:lock:{jid}", "worker-a:token-1")
    # requeue_count already at max (3)
    await valkey_client.hset(job_key, mapping={"requeue_count": "3", "judgment_id": jid})

    requeued, dropped, already_done = await _reaper_cycle(valkey_client)

    assert requeued == 0
    assert dropped == 1
    assert already_done == 0

    # Not in pending
    pending = await valkey_client.lrange(PENDING_KEY, 0, -1)
    assert jid not in pending

    # Inflight cleaned
    inflight = await valkey_client.lrange(INFLIGHT_KEY, 0, -1)
    assert jid not in inflight

    # The hash survives as a tombstone: deleting it would let the reconciler rebuild the job
    # with a fresh budget, so the database hold must be applied before it is cleared.
    assert await valkey_client.hget(job_key, "reaper_dropped") in (b"true", "true")
    assert await valkey_client.hget(job_key, "reaper_dropped_token") in (b"worker-a:token-1", "worker-a:token-1")

    # Lock key deleted
    lock_exists = await valkey_client.exists(f"judge:lock:{jid}")
    assert lock_exists == 0


async def test_exhausted_custom_validator_job_keeps_hash_for_reconciliation(valkey_client):
    """Validator validation drops keep token metadata so PG can be marked invalid."""
    jid = "validator-token-1"
    job_key = f"{JOB_HASH_PREFIX}:{jid}"

    old_ts = time.time() - 600
    await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: old_ts})
    await valkey_client.rpush(INFLIGHT_KEY, jid)
    await valkey_client.hset(
        job_key,
        mapping={
            "validation_id": jid,
            "domain": "contest",
            "problem_id": "problem-1",
            "candidate_token": jid,
            "requeue_count": "3",
            "job_kind": "custom_validator_validation",
        },
    )

    requeued, dropped, already_done = await _reaper_cycle(valkey_client)

    assert requeued == 0
    assert dropped == 1
    assert already_done == 0
    assert jid not in await valkey_client.lrange(PENDING_KEY, 0, -1)
    assert jid not in await valkey_client.lrange(INFLIGHT_KEY, 0, -1)
    assert await valkey_client.hget(job_key, "reaper_dropped") in (b"true", "true")


async def test_stale_candidate_with_refreshed_deadline_is_not_requeued(
    valkey_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A candidate selected before a new attempt starts cannot delete its lock."""
    from autojudge import queue_ops as queue_ops_module
    from autojudge import reaper as reaper_module

    jid = "judgment-refreshed"
    job_key = f"{JOB_HASH_PREFIX}:{jid}"
    lock_key = f"judge:lock:{jid}"
    await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: time.time() - 600})
    await valkey_client.rpush(INFLIGHT_KEY, jid)
    await valkey_client.hset(job_key, mapping={"requeue_count": "0", "judgment_id": jid})

    original = queue_ops_module.reap_stale_job

    async def _refresh_then_reap(*args, **kwargs):
        await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: time.time()})
        await valkey_client.set(lock_key, "new-attempt")
        return await original(*args, **kwargs)

    monkeypatch.setattr(reaper_module.settings, "REAPER_STALE_THRESHOLD_MINUTES", 5.0)
    monkeypatch.setattr(reaper_module, "reap_stale_job", _refresh_then_reap)

    assert await _reaper_cycle(valkey_client) == (0, 0, 0)
    assert await valkey_client.get(lock_key) == "new-attempt"
    assert await valkey_client.lrange(INFLIGHT_KEY, 0, -1) == [jid]
    assert await valkey_client.lrange(PENDING_KEY, 0, -1) == []


async def test_two_reapers_can_requeue_a_stale_job_only_once(valkey_client) -> None:
    """Atomic stale transitions prevent duplicate pushes across worker replicas."""
    jid = "judgment-two-reapers"
    job_key = f"{JOB_HASH_PREFIX}:{jid}"
    await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: time.time() - 600})
    await valkey_client.rpush(INFLIGHT_KEY, jid)
    await valkey_client.hset(job_key, mapping={"requeue_count": "0", "judgment_id": jid})

    results = await asyncio.gather(_reaper_cycle(valkey_client), _reaper_cycle(valkey_client))

    assert sum(result[0] for result in results) == 1
    assert await valkey_client.lrange(PENDING_KEY, 0, -1) == [jid]
    assert await valkey_client.hget(job_key, "requeue_count") in (b"1", "1")


async def test_stale_deadline_without_inflight_membership_is_only_cleaned(valkey_client) -> None:
    """A stray old score cannot make the reaper duplicate queued work."""
    jid = "judgment-stray-deadline"
    job_key = f"{JOB_HASH_PREFIX}:{jid}"
    await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: time.time() - 600})
    await valkey_client.rpush(PENDING_KEY, jid)
    await valkey_client.hset(job_key, mapping={"requeue_count": "0", "judgment_id": jid})

    assert await _reaper_cycle(valkey_client) == (0, 0, 0)
    assert await valkey_client.zscore(INFLIGHT_TIMES_KEY, jid) is None
    assert await valkey_client.lrange(PENDING_KEY, 0, -1) == [jid]


# ---------------------------------------------------------------------------
# Tests — reaper_loop
# ---------------------------------------------------------------------------


async def test_reaper_respects_shutdown_event(valkey_client):
    """reaper_loop exits promptly when shutdown_event is already set."""
    shutdown = asyncio.Event()
    shutdown.set()

    # Should return quickly — initial sleep + immediate exit from while loop
    await asyncio.wait_for(
        reaper_loop(shutdown, valkey_client),
        timeout=5.0,
    )
    # If we reach here without TimeoutError, the reaper respected the shutdown


async def test_profiling_uses_its_own_longer_threshold(valkey_client, monkeypatch):
    """A profiling job in flight past the submission threshold is left alone.

    Profiling runs the reference implementation once per repetition per test
    case, so it stays legitimately in flight far longer than any submission.
    Sharing one threshold meant a slow reference implementation on a many-case
    problem was reaped mid-run and retried until it hit the requeue ceiling.
    """
    from autojudge import reaper as _mod

    monkeypatch.setattr(_mod.settings, "REAPER_STALE_THRESHOLD_MINUTES", 5.0, raising=False)
    monkeypatch.setattr(_mod.settings, "PROFILING_REAPER_STALE_THRESHOLD_MINUTES", 10.0, raising=False)

    # Seven minutes in flight: past the submission threshold, inside profiling's.
    seven_minutes_ago = time.time() - 420
    profiling_jid = "profiling-run-1"
    submission_jid = "judgment-slow-1"
    for jid, kind in ((profiling_jid, "profiling"), (submission_jid, "submission")):
        await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: seven_minutes_ago})
        await valkey_client.rpush(INFLIGHT_KEY, jid)
        await valkey_client.hset(
            f"{JOB_HASH_PREFIX}:{jid}",
            mapping={"requeue_count": "0", "judgment_id": jid, "job_kind": kind},
        )

    requeued, _dropped, _already_done = await _reaper_cycle(valkey_client)

    # Only the submission was reaped.
    assert requeued == 1
    assert profiling_jid in await valkey_client.lrange(INFLIGHT_KEY, 0, -1)
    assert submission_jid not in await valkey_client.lrange(INFLIGHT_KEY, 0, -1)
    # And the profiling job's own bookkeeping is untouched, not merely skipped.
    assert profiling_jid in await valkey_client.zrange(INFLIGHT_TIMES_KEY, 0, -1)
    assert await valkey_client.hget(f"{JOB_HASH_PREFIX}:{profiling_jid}", "requeue_count") in (b"0", "0")


async def test_profiling_is_still_reaped_once_its_own_threshold_passes(valkey_client, monkeypatch):
    """The longer threshold delays the reaper; it does not disable it."""
    from autojudge import reaper as _mod

    monkeypatch.setattr(_mod.settings, "REAPER_STALE_THRESHOLD_MINUTES", 5.0, raising=False)
    monkeypatch.setattr(_mod.settings, "PROFILING_REAPER_STALE_THRESHOLD_MINUTES", 10.0, raising=False)

    jid = "profiling-run-2"
    await valkey_client.zadd(INFLIGHT_TIMES_KEY, {jid: time.time() - 700})
    await valkey_client.rpush(INFLIGHT_KEY, jid)
    await valkey_client.hset(
        f"{JOB_HASH_PREFIX}:{jid}",
        mapping={"requeue_count": "0", "judgment_id": jid, "job_kind": "profiling"},
    )

    requeued, _dropped, _already_done = await _reaper_cycle(valkey_client)

    assert requeued == 1
    # Requeued onto the profiling queue, not the submission one.
    assert jid in await valkey_client.lrange(PROFILING_KEY, 0, -1)
