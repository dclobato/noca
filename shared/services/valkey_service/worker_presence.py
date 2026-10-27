#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Worker presence registration and dashboard queries backed by Valkey."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, cast

from shared.services.valkey_service.errors import is_recoverable_valkey_error

WORKER_PRESENCE_PREFIX = "noca:worker-presence"

#: Days a worker may stay unseen before its durable registry records are pruned.
#: The live marker expires on its own; the ``seen`` and ``last-jobs`` hashes are
#: durable, so without this bound every restart of a worker without a configured
#: ``NOCA_*_WORKER_ID`` would leave one permanent field behind.
PRESENCE_RETENTION_DAYS = 7

#: Optional payload field in which an autojudge publishes its interactive watchdog.
_WATCHDOG_FIELD = "interactive_watchdog_seconds"

_HEARTBEAT_SCRIPT = """
redis.call("HSET", KEYS[1], ARGV[1], ARGV[2])
redis.call("SET", KEYS[2], ARGV[3], "EX", ARGV[4])
return 1
"""

_REMOVE_SCRIPT = """
redis.call("HDEL", KEYS[1], ARGV[1])
redis.call("DEL", KEYS[2])
redis.call("HDEL", KEYS[3], ARGV[1])
return 1
"""

# Compare-and-delete: ARGV holds (field, expected registry value) pairs and a
# field is dropped only while it still carries the value the prune pass read.
# A heartbeat landing between the read and this call rewrites the value, so a
# revived worker is left alone instead of losing its freshly published record.
_PRUNE_SCRIPT = """
local removed = 0
for i = 1, #ARGV, 2 do
  if redis.call("HGET", KEYS[1], ARGV[i]) == ARGV[i + 1] then
    redis.call("HDEL", KEYS[1], ARGV[i])
    redis.call("HDEL", KEYS[2], ARGV[i])
    removed = removed + 1
  end
end
return removed
"""


class WorkerClass(StrEnum):
    """Process classes that publish Valkey presence.

    The worker classes (autojudge, aiassistant, rating, mailer, renderer,
    similarity) are displayed by the Arena administration dashboard and, except
    for the always-on rating and renderer workers, participate in the pause
    machinery.
    The renderer holds no database credentials, so it has no pause state to
    reconcile. The HTTP server classes (web,
    arena, animator) are presence-only: they are monitored by the healthmonitor
    module and must never appear in pause/dashboard UIs.
    """

    AUTOJUDGE = "autojudge"
    AIASSISTANT = "aiassistant"
    RATING = "rating"
    MAILER = "mailer"
    RENDERER = "renderer"
    SIMILARITY = "similarity"
    WEB = "web"
    ARENA = "arena"
    ANIMATOR = "animator"


@dataclass(frozen=True, slots=True)
class WorkerPresence:
    """Dashboard representation of one previously seen worker."""

    worker_class: WorkerClass
    worker_id: str
    started_at: datetime
    last_seen_at: datetime
    online: bool
    last_job_at: datetime | None = None
    #: Interactive watchdog the live process enforces, or ``None`` when it does not
    #: publish one (another worker class, an older autojudge, or an offline worker).
    interactive_watchdog_seconds: int | None = None


WorkerPresenceClient = Any


def resolve_worker_id(configured_worker_id: str) -> str:
    """Return a configured worker ID or a process-unique host fallback.

    Args:
        configured_worker_id: Optional ID supplied by worker configuration.

    Returns:
        The stripped configured ID, or ``<fqdn>:<pid>`` when it is empty.
    """
    resolved = configured_worker_id.strip()
    return resolved or f"{socket.getfqdn()}:{os.getpid()}"


def worker_registry_key(worker_class: WorkerClass) -> str:
    """Return the durable registry hash key for a worker class."""
    return f"{WORKER_PRESENCE_PREFIX}:{worker_class.value}:seen"


def worker_live_key(worker_class: WorkerClass, worker_id: str) -> str:
    """Return the expiring live-presence key for one worker."""
    return f"{WORKER_PRESENCE_PREFIX}:{worker_class.value}:live:{worker_id}"


def worker_last_jobs_key(worker_class: WorkerClass) -> str:
    """Return the durable last-job hash key for a worker class."""
    return f"{WORKER_PRESENCE_PREFIX}:{worker_class.value}:last-jobs"


async def publish_worker_presence(
    client: WorkerPresenceClient,
    *,
    worker_class: WorkerClass,
    worker_id: str,
    started_at: datetime,
    ttl_seconds: int,
    observed_at: datetime | None = None,
    interactive_watchdog_seconds: int | None = None,
) -> None:
    """Atomically register a worker and refresh its expiring live marker.

    Args:
        client: Connected raw Valkey client or ``ValkeyRuntime``.
        worker_class: Worker process class.
        worker_id: Stable worker identifier.
        started_at: Start time for the current process instance.
        ttl_seconds: Expiry for the live marker.
        observed_at: Heartbeat time. Defaults to the current UTC time.
        interactive_watchdog_seconds: Interactive watchdog this autojudge enforces.
            Omitted from the payload when ``None``, so other worker classes publish
            exactly the record they always did.
    """
    started_text = started_at.astimezone(UTC).isoformat()
    last_seen_text = (observed_at or datetime.now(UTC)).astimezone(UTC).isoformat()
    record: dict[str, str | int] = {
        "worker_id": worker_id,
        "started_at": started_text,
        "last_seen_at": last_seen_text,
    }
    if interactive_watchdog_seconds is not None:
        record[_WATCHDOG_FIELD] = interactive_watchdog_seconds
    payload = json.dumps(record, separators=(",", ":"))
    await client.eval(
        _HEARTBEAT_SCRIPT,
        2,
        worker_registry_key(worker_class),
        worker_live_key(worker_class, worker_id),
        worker_id,
        payload,
        payload,
        str(ttl_seconds),
    )


async def publish_worker_last_job(
    client: WorkerPresenceClient,
    *,
    worker_class: WorkerClass,
    worker_id: str,
    started_at: datetime | None = None,
) -> None:
    """Record the start time of the most recent job for one worker instance.

    Args:
        client: Connected raw Valkey client or ``ValkeyRuntime``.
        worker_class: Worker process class.
        worker_id: Stable worker identifier.
        started_at: Job start time. Defaults to the current UTC time.
    """
    value = (started_at or datetime.now(UTC)).astimezone(UTC).isoformat()
    await client.hset(worker_last_jobs_key(worker_class), worker_id, value)


async def remove_worker(
    client: WorkerPresenceClient,
    *,
    worker_class: WorkerClass,
    worker_id: str,
) -> None:
    """Remove one worker from the dashboard until its next heartbeat."""
    await client.eval(
        _REMOVE_SCRIPT,
        3,
        worker_registry_key(worker_class),
        worker_live_key(worker_class, worker_id),
        worker_last_jobs_key(worker_class),
        worker_id,
    )


async def mark_worker_offline(
    client: WorkerPresenceClient,
    *,
    worker_class: WorkerClass,
    worker_id: str,
) -> None:
    """Delete a live marker while retaining the durable seen-worker record."""
    await client.delete(worker_live_key(worker_class, worker_id))


async def read_worker_availability(client: WorkerPresenceClient, worker_class: WorkerClass) -> bool | None:
    """Read live markers without conflating an outage with absent workers.

    Args:
        client: Connected raw Valkey client or ``ValkeyRuntime``.
        worker_class: Process class whose registered live markers to inspect.

    Returns:
        True if any worker has a live marker, False for confirmed absence, or
        None when a recoverable read failure prevents determining availability.
        Registry metadata and advisory runtime health flags are not consulted.
    """
    try:
        registry = await client.hgetall(worker_registry_key(worker_class))
        if registry is None:
            return None
        if not registry:
            return False
        live_keys = [worker_live_key(worker_class, _decode(worker_id)) for worker_id in registry]
        live_values = await client.mget(live_keys)
        if live_values is None or len(live_values) != len(live_keys):
            return None
        return any(value is not None for value in live_values)
    except Exception as exc:
        if is_recoverable_valkey_error(exc):
            return None
        raise


async def list_workers(
    client: WorkerPresenceClient,
    worker_class: WorkerClass,
) -> list[WorkerPresence]:
    """Return all seen workers of a class, with current online status."""
    raw_registry = await client.hgetall(worker_registry_key(worker_class))
    if not raw_registry:
        return []

    registry = {_decode(field): _parse_registry_value(_decode(value)) for field, value in raw_registry.items()}
    worker_ids = sorted(registry)
    live_values = await client.mget([worker_live_key(worker_class, worker_id) for worker_id in worker_ids])
    if live_values is None:
        live_values = [None] * len(worker_ids)

    raw_last_jobs = await client.hmget(worker_last_jobs_key(worker_class), worker_ids)
    if raw_last_jobs is None:
        raw_last_jobs = [None] * len(worker_ids)

    workers = [
        WorkerPresence(
            worker_class=worker_class,
            worker_id=worker_id,
            started_at=registry[worker_id][0],
            last_seen_at=registry[worker_id][1],
            online=live_value is not None,
            last_job_at=_parse_last_job(last_job_raw),
            interactive_watchdog_seconds=_parse_watchdog(live_value),
        )
        for worker_id, live_value, last_job_raw in zip(worker_ids, live_values, raw_last_jobs, strict=True)
    ]
    return sorted(workers, key=lambda worker: (not worker.online, worker.worker_id.casefold()))


async def list_all_workers(
    client: WorkerPresenceClient,
) -> dict[WorkerClass, list[WorkerPresence]]:
    """Return dashboard worker rows grouped by worker class."""
    rows = await asyncio.gather(*(list_workers(client, worker_class) for worker_class in WorkerClass))
    return dict(zip(WorkerClass, rows, strict=True))


async def prune_stale_workers(
    client: WorkerPresenceClient,
    *,
    worker_class: WorkerClass,
    older_than_days: int = PRESENCE_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """Delete durable registry records of workers unseen for too long.

    The live marker of a running worker expires on its own, but the ``seen`` and
    ``last-jobs`` hashes are durable: without this pass every restart of a worker
    that derives its ID from ``<fqdn>:<pid>`` leaves one field behind forever.

    A worker that still holds a live marker is never pruned, and the deletion is
    a compare-and-delete against the value that was read, so a heartbeat racing
    the pass keeps its record.

    Args:
        client: Connected raw Valkey client or ``ValkeyRuntime``.
        worker_class: Worker process class to prune.
        older_than_days: Days a worker may stay unseen before being pruned.
        now: Reference time for the cutoff. Defaults to the current UTC time.

    Returns:
        The number of worker records removed.
    """
    raw_registry = await client.hgetall(worker_registry_key(worker_class))
    if not raw_registry:
        return 0

    cutoff = (now or datetime.now(UTC)) - timedelta(days=older_than_days)
    candidates: list[tuple[str, str]] = []
    for raw_field, raw_value in raw_registry.items():
        field = _decode(raw_field)
        value = _decode(raw_value)
        try:
            _, last_seen_at = _parse_registry_value(value)
        except ValueError, KeyError, TypeError:
            # Unparseable records also break list_workers(), so drop them too.
            candidates.append((field, value))
            continue
        if last_seen_at < cutoff:
            candidates.append((field, value))
    if not candidates:
        return 0

    # A legacy start-only record reports its start time as last-seen, so a
    # long-running worker can look stale; its live marker proves otherwise.
    live_values = await client.mget([worker_live_key(worker_class, field) for field, _ in candidates])
    if live_values is None:
        live_values = [None] * len(candidates)
    prunable = [
        argument
        for (field, value), live_value in zip(candidates, live_values, strict=True)
        if live_value is None
        for argument in (field, value)
    ]
    if not prunable:
        return 0

    removed = await client.eval(
        _PRUNE_SCRIPT,
        2,
        worker_registry_key(worker_class),
        worker_last_jobs_key(worker_class),
        *prunable,
    )
    return int(removed)


async def prune_all_stale_workers(
    client: WorkerPresenceClient,
    *,
    older_than_days: int = PRESENCE_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """Prune stale registry records across every worker class.

    Args:
        client: Connected raw Valkey client or ``ValkeyRuntime``.
        older_than_days: Days a worker may stay unseen before being pruned.
        now: Reference time for the cutoff. Defaults to the current UTC time.

    Returns:
        The total number of worker records removed.
    """
    removed = await asyncio.gather(
        *(
            prune_stale_workers(client, worker_class=worker_class, older_than_days=older_than_days, now=now)
            for worker_class in WorkerClass
        )
    )
    return sum(removed)


async def worker_presence_loop(
    client: WorkerPresenceClient,
    *,
    worker_class: WorkerClass,
    worker_id: str,
    started_at: datetime,
    interval_seconds: float,
    ttl_seconds: int,
    stop_event: asyncio.Event,
    interactive_watchdog_seconds: int | None = None,
) -> None:
    """Publish immediately and then periodically until shutdown is requested."""
    while not stop_event.is_set():
        await publish_worker_presence(
            client,
            worker_class=worker_class,
            worker_id=worker_id,
            started_at=started_at,
            ttl_seconds=ttl_seconds,
            interactive_watchdog_seconds=interactive_watchdog_seconds,
        )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue


def _decode(value: object) -> str:
    """Decode raw Valkey bytes while preserving string clients."""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return cast(str, value)


def _parse_last_job(value: str | None) -> datetime | None:
    """Parse a last-job ISO timestamp from Valkey, returning None when absent or malformed."""
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError, TypeError:
        return None


def _parse_watchdog(value: object) -> int | None:
    """Read the published interactive watchdog from a live-marker payload.

    Anything but a positive integer -- no marker, a legacy timestamp-only value,
    a payload without the field, a malformed one -- is reported as unknown rather
    than raised, so a bad record can never break the presence consumers.
    """
    if value is None:
        return None
    try:
        payload = json.loads(_decode(value))
    except ValueError, TypeError:
        return None
    seconds = payload.get(_WATCHDOG_FIELD) if isinstance(payload, dict) else None
    if isinstance(seconds, int) and not isinstance(seconds, bool) and seconds > 0:
        return seconds
    return None


def _parse_registry_value(value: str) -> tuple[datetime, datetime]:
    """Parse current JSON records and legacy start-timestamp-only records."""
    try:
        payload = json.loads(value)
    except json.JSONDecodeError:
        started_at = datetime.fromisoformat(value)
        return started_at, started_at
    started_at = datetime.fromisoformat(payload["started_at"])
    last_seen_at = datetime.fromisoformat(payload.get("last_seen_at", payload["started_at"]))
    return started_at, last_seen_at
