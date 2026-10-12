#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Idempotent enqueue, job state, class pacing and deferral for the mail queue (issue #293).

This is the shared contract the mailer worker and any producer (the Arena
announcement outbox, #294) rely on; it holds no Arena knowledge and reads no
application table. Every operation here is one atomic Valkey script and takes
either a ``valkey.asyncio`` client or a :class:`ValkeyRuntime` -- both expose
``eval`` (the runtime's returns ``None`` on a recoverable outage).

Keys, besides the queue keys of :mod:`constants`:

``mail:state:<job_id>``
    Hash ``state`` / ``enqueued_at`` / ``updated_at``, written only for jobs
    whose id the caller supplied. It outlives the job hash for
    :func:`mail_state_horizon_seconds`, which is what makes a repeated enqueue a
    no-op after the job completed or its hash expired. An absent record never
    proves delivery.
``mail:rate:<rate_key>``
    Fixed one-minute counter of real delivery attempts for one sub-limiter.
``mail:queue:deferred``
    ZSET of jobs parked because their ``rate_key`` had no capacity; the score is
    the earliest time they may be tried again.

State machine (terminal states are final)::

    queued -> deferred -> queued -> delivered | rejected | expired | exhausted | discarded
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, cast

from shared.queue_schema import MailJob, MailJobState
from shared.services.valkey_service.constants import (
    MAIL_RATE_PREFIX,
    MAIL_STATE_PREFIX,
    QUEUE_MAIL_DEFERRED_KEY,
    QUEUE_MAIL_INFLIGHT_KEY,
    QUEUE_MAIL_INFLIGHT_TIMES_KEY,
    QUEUE_MAIL_JOB_HASH_PREFIX,
    QUEUE_MAIL_PENDING_KEY,
)

# How long the state record outlives the longest a job could still be delivered
# (``NOCA_EMAIL_QUEUE_JOB_TTL_SECONDS``). A producer must stop recovering a
# given job id no later than ``enqueued_at + mail_state_horizon_seconds(ttl)``.
MAIL_STATE_GRACE_SECONDS = 86_400

ENQUEUED = "enqueued"
DUPLICATE = "duplicate"

# KEYS: job hash, pending list, state record.
# ARGV: job ttl, state ttl, job id, now, idempotent flag, then field/value pairs.
_ENQUEUE_SCRIPT = """
if redis.call("EXISTS", KEYS[1]) == 1 then
    return "duplicate"
end
if ARGV[5] == "1" then
    if redis.call("EXISTS", KEYS[3]) == 1 then
        return "duplicate"
    end
end
redis.call("HSET", KEYS[1], unpack(ARGV, 6))
redis.call("EXPIRE", KEYS[1], ARGV[1])
if ARGV[5] == "1" then
    redis.call("HSET", KEYS[3], "state", "queued", "enqueued_at", ARGV[4], "updated_at", ARGV[4])
    redis.call("EXPIRE", KEYS[3], ARGV[2])
end
redis.call("LPUSH", KEYS[2], ARGV[3])
return "enqueued"
"""

# KEYS: pending, inflight, inflight times, deferred, job hash, state record.
# ARGV: job id, terminal state (may be empty), now.
_COMPLETE_SCRIPT = """
redis.call("LREM", KEYS[1], 0, ARGV[1])
redis.call("LREM", KEYS[2], 0, ARGV[1])
redis.call("ZREM", KEYS[3], ARGV[1])
redis.call("ZREM", KEYS[4], ARGV[1])
redis.call("DEL", KEYS[5])
if ARGV[2] ~= "" and redis.call("EXISTS", KEYS[6]) == 1 then
    local current = redis.call("HGET", KEYS[6], "state")
    if current == "queued" or current == "deferred" then
        redis.call("HSET", KEYS[6], "state", ARGV[2], "updated_at", ARGV[3])
    end
end
return 1
"""

# Check-then-consume: a denied attempt spends nothing.
# KEYS: counter. ARGV: limit, window seconds. Returns {allowed, retry_after_ms}.
_CLASS_CAPACITY_SCRIPT = """
local count = tonumber(redis.call("GET", KEYS[1]) or "0")
if count >= tonumber(ARGV[1]) then
    local ttl = redis.call("PTTL", KEYS[1])
    if ttl < 0 then
        redis.call("EXPIRE", KEYS[1], ARGV[2])
        ttl = tonumber(ARGV[2]) * 1000
    end
    return {0, ttl}
end
count = redis.call("INCR", KEYS[1])
if count == 1 or redis.call("PTTL", KEYS[1]) < 0 then
    redis.call("EXPIRE", KEYS[1], ARGV[2])
end
return {1, 0}
"""

# Move one inflight job to the deferred set without touching its hash (age,
# TTL, requeue_count), so deferral spends neither an attempt nor the TTL.
# KEYS: inflight, inflight times, deferred, state record. ARGV: job id, not-before, now.
_DEFER_SCRIPT = """
if not redis.call("LPOS", KEYS[1], ARGV[1]) then
    return "not_inflight"
end
redis.call("LREM", KEYS[1], 0, ARGV[1])
redis.call("ZREM", KEYS[2], ARGV[1])
redis.call("ZADD", KEYS[3], ARGV[2], ARGV[1])
if redis.call("EXISTS", KEYS[4]) == 1 then
    local current = redis.call("HGET", KEYS[4], "state")
    if current == "queued" or current == "deferred" then
        redis.call("HSET", KEYS[4], "state", "deferred", "updated_at", ARGV[3])
    end
end
return "deferred"
"""

# Re-pend due deferred jobs (next in line for the consumer); a job whose hash
# is gone has outlived its TTL and is marked expired instead.
# KEYS: deferred, pending. ARGV: now, batch, job prefix, state prefix.
_PROMOTE_SCRIPT = """
local ids = redis.call("ZRANGEBYSCORE", KEYS[1], "-inf", ARGV[1], "LIMIT", 0, tonumber(ARGV[2]))
local promoted = 0
local expired = 0
for _, id in ipairs(ids) do
    redis.call("ZREM", KEYS[1], id)
    local state_key = ARGV[4] .. ":" .. id
    local current = nil
    if redis.call("EXISTS", state_key) == 1 then
        current = redis.call("HGET", state_key, "state")
    end
    if redis.call("EXISTS", ARGV[3] .. ":" .. id) == 1 then
        redis.call("RPUSH", KEYS[2], id)
        if current == "deferred" then
            redis.call("HSET", state_key, "state", "queued", "updated_at", ARGV[1])
        end
        promoted = promoted + 1
    else
        if current == "queued" or current == "deferred" then
            redis.call("HSET", state_key, "state", "expired", "updated_at", ARGV[1])
        end
        expired = expired + 1
    end
end
return {promoted, expired}
"""

# Requeue-or-drop for one stale inflight job; see queue_ops for the rationale.
# KEYS: pending, inflight, inflight times, job hash, state record.
# ARGV: job id, requeue cap, now.
REQUEUE_STALE_SCRIPT = """
local jid = ARGV[1]
local max_requeues = tonumber(ARGV[2])
local function settle(state)
    if redis.call("EXISTS", KEYS[5]) == 1 then
        local current = redis.call("HGET", KEYS[5], "state")
        if current == "queued" or current == "deferred" then
            redis.call("HSET", KEYS[5], "state", state, "updated_at", ARGV[3])
        end
    end
end
if not redis.call("LPOS", KEYS[2], jid) then
    redis.call("ZREM", KEYS[3], jid)
    return "not_inflight"
end
if redis.call("EXISTS", KEYS[4]) == 0 then
    redis.call("LREM", KEYS[2], 0, jid)
    redis.call("ZREM", KEYS[3], jid)
    settle("expired")
    return "expired"
end
local requeue_count = tonumber(redis.call("HGET", KEYS[4], "requeue_count") or "0") or 0
if requeue_count >= max_requeues then
    redis.call("DEL", KEYS[4])
    redis.call("LREM", KEYS[2], 0, jid)
    redis.call("ZREM", KEYS[3], jid)
    settle("exhausted")
    return "dropped"
end
redis.call("HSET", KEYS[4], "requeue_count", requeue_count + 1)
redis.call("LREM", KEYS[2], 0, jid)
redis.call("ZREM", KEYS[3], jid)
redis.call("LPUSH", KEYS[1], jid)
return "requeued"
"""


class MailQueueUnavailableError(RuntimeError):
    """Raised when a mail queue operation could not reach Valkey (nothing was buffered)."""


def mail_state_horizon_seconds(job_ttl_seconds: int) -> int:
    """How long a job's state record (and so its deduplication) is kept.

    Args:
        job_ttl_seconds: ``NOCA_EMAIL_QUEUE_JOB_TTL_SECONDS``.

    Returns:
        Seconds after the first enqueue during which the same id is refused.
        A producer's recovery/pruning window must not exceed this.
    """
    return job_ttl_seconds + MAIL_STATE_GRACE_SECONDS


def state_key(job_id: str) -> str:
    """Return the Valkey key of one job's state record."""
    return f"{MAIL_STATE_PREFIX}:{job_id}"


def job_key(job_id: str) -> str:
    """Return the Valkey key of one job's payload hash."""
    return f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{job_id}"


def rate_counter_key(rate_key: str) -> str:
    """Return the Valkey key counting attempts for one sub-limiter."""
    return f"{MAIL_RATE_PREFIX}:{rate_key}"


async def _eval(target: Any, script: str, keys: list[str], args: list[str]) -> Any:
    """Run a script on a client or runtime. A runtime answers ``None`` on a recoverable outage."""
    result = target.eval(script, len(keys), *keys, *args)
    if asyncio.iscoroutine(result):
        result = await result
    return result


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def enqueue_mail_job_with_client(target: Any, job: MailJob, *, ttl_seconds: int) -> str:
    """Store the job and pend it, unless the same logical job already exists.

    Returns:
        ``"enqueued"``, or ``"duplicate"`` when the id is already known (queued,
        in flight, deferred, finished, or expired within the horizon). A
        duplicate touches nothing: no second list entry, no renewed age or TTL.

    Raises:
        MailQueueUnavailableError: ``target`` is a runtime and Valkey is down.
    """
    pairs: list[str] = []
    for field, value in job.model_dump(mode="python", exclude_none=True).items():
        pairs.extend((field, str(value).lower() if isinstance(value, bool) else str(value)))
    result = await _eval(
        target,
        _ENQUEUE_SCRIPT,
        [job_key(job.job_id), QUEUE_MAIL_PENDING_KEY, state_key(job.job_id)],
        [
            str(ttl_seconds),
            str(mail_state_horizon_seconds(ttl_seconds)),
            job.job_id,
            repr(job.enqueued_at),
            "1" if job.idempotent else "0",
            *pairs,
        ],
    )
    if result is None:
        raise MailQueueUnavailableError("Valkey is unavailable; the mail job was not queued")
    return _text(result)


async def complete_mail_job_with_client(
    client: Any, job_id: str, *, state: MailJobState | None = None, now: float | None = None
) -> None:
    """Clear every queue key of a terminal job, recording ``state`` in the same step.

    Raises:
        MailQueueUnavailableError: ``client`` is a runtime and Valkey is down.
    """
    result = await _eval(
        client,
        _COMPLETE_SCRIPT,
        [
            QUEUE_MAIL_PENDING_KEY,
            QUEUE_MAIL_INFLIGHT_KEY,
            QUEUE_MAIL_INFLIGHT_TIMES_KEY,
            QUEUE_MAIL_DEFERRED_KEY,
            job_key(job_id),
            state_key(job_id),
        ],
        [job_id, state.value if state else "", repr(time.time() if now is None else now)],
    )
    if result is None:
        raise MailQueueUnavailableError("Valkey is unavailable; the mail job was not completed")


async def consume_class_capacity(target: Any, rate_key: str, *, limit: int, window_seconds: int = 60) -> float:
    """Spend one delivery attempt of ``rate_key``'s budget if it has capacity.

    Returns:
        ``0.0`` when the attempt may proceed (capacity was consumed), otherwise
        the seconds until the window resets (nothing was consumed).

    Raises:
        MailQueueUnavailableError: Valkey could not be reached.
    """
    result = await _eval(
        target, _CLASS_CAPACITY_SCRIPT, [rate_counter_key(rate_key)], [str(limit), str(window_seconds)]
    )
    if not isinstance(result, list | tuple) or len(result) != 2:
        raise MailQueueUnavailableError("Valkey is unavailable; class capacity could not be checked")
    if int(result[0]) == 1:
        return 0.0
    return max(0.001, int(result[1]) / 1000)


async def defer_mail_job(target: Any, job_id: str, *, not_before: float, now: float) -> str:
    """Park an inflight job until ``not_before`` without spending attempt, age or TTL."""
    result = await _eval(
        target,
        _DEFER_SCRIPT,
        [QUEUE_MAIL_INFLIGHT_KEY, QUEUE_MAIL_INFLIGHT_TIMES_KEY, QUEUE_MAIL_DEFERRED_KEY, state_key(job_id)],
        [job_id, repr(not_before), repr(now)],
    )
    return "unavailable" if result is None else _text(result)


async def promote_due_deferred(target: Any, *, now: float, batch: int = 100) -> tuple[int, int]:
    """Re-pend deferred jobs whose time has come.

    Returns:
        ``(promoted, expired)``; ``(0, 0)`` when Valkey is unreachable.
    """
    result = await _eval(
        target,
        _PROMOTE_SCRIPT,
        [QUEUE_MAIL_DEFERRED_KEY, QUEUE_MAIL_PENDING_KEY],
        [repr(now), str(batch), QUEUE_MAIL_JOB_HASH_PREFIX, MAIL_STATE_PREFIX],
    )
    if not isinstance(result, list | tuple) or len(result) != 2:
        return 0, 0
    return int(result[0]), int(result[1])


async def get_mail_job_state(target: Any, job_id: str) -> MailJobState | None:
    """Return the recorded state of an idempotent job.

    Returns:
        The state, or ``None`` when no record exists (the id was never enqueued
        idempotently, or it is past the horizon). ``None`` is **not** proof of
        delivery and **not** permission to enqueue again inside the horizon.

    Raises:
        MailQueueUnavailableError: Valkey could not be reached.
    """
    result = await _eval(target, "return redis.call('HGET', KEYS[1], 'state') or ''", [state_key(job_id)], [])
    if result is None:
        raise MailQueueUnavailableError("Valkey is unavailable; the job state could not be read")
    try:
        return MailJobState(_text(result))
    except ValueError:
        return None


async def mail_deferred_count(client: Any) -> int:
    """Return how many jobs are parked in the deferred set."""
    return int(cast(int, await client.zcard(QUEUE_MAIL_DEFERRED_KEY)))
