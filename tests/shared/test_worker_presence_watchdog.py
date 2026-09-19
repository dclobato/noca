#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The optional interactive-watchdog field of the worker-presence payload."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from shared.services.valkey_service.worker_presence import (
    WorkerClass,
    list_workers,
    prune_stale_workers,
    publish_worker_presence,
    worker_live_key,
    worker_presence_loop,
    worker_registry_key,
)

_STARTED = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)


async def _publish(client: Any, worker_id: str, watchdog: int | None, *, worker_class: WorkerClass) -> None:
    await publish_worker_presence(
        client,
        worker_class=worker_class,
        worker_id=worker_id,
        started_at=_STARTED,
        ttl_seconds=60,
        observed_at=_STARTED,
        interactive_watchdog_seconds=watchdog,
    )


@pytest.mark.asyncio
async def test_published_watchdog_round_trips_against_real_valkey_db_15(valkey_client: Any) -> None:
    """An autojudge's watchdog lands in both records and comes back on its row."""
    await _publish(valkey_client, "judge-1", 60, worker_class=WorkerClass.AUTOJUDGE)

    registry = json.loads(await valkey_client.hget(worker_registry_key(WorkerClass.AUTOJUDGE), "judge-1"))
    live = json.loads(await valkey_client.get(worker_live_key(WorkerClass.AUTOJUDGE, "judge-1")))
    assert registry["interactive_watchdog_seconds"] == live["interactive_watchdog_seconds"] == 60

    [row] = await list_workers(valkey_client, WorkerClass.AUTOJUDGE)
    assert row.online is True
    assert row.interactive_watchdog_seconds == 60


@pytest.mark.asyncio
async def test_worker_without_watchdog_publishes_the_old_payload_against_real_valkey_db_15(
    valkey_client: Any,
) -> None:
    """Omitting the value leaves the payload exactly as other worker classes write it."""
    await _publish(valkey_client, "mailer-1", None, worker_class=WorkerClass.MAILER)

    live = json.loads(await valkey_client.get(worker_live_key(WorkerClass.MAILER, "mailer-1")))
    assert set(live) == {"worker_id", "started_at", "last_seen_at"}
    [row] = await list_workers(valkey_client, WorkerClass.MAILER)
    assert row.interactive_watchdog_seconds is None


@pytest.mark.asyncio
async def test_offline_worker_reports_no_watchdog_against_real_valkey_db_15(valkey_client: Any) -> None:
    """Only the live marker is read, so a stopped worker's durable record carries no value."""
    await _publish(valkey_client, "judge-gone", 30, worker_class=WorkerClass.AUTOJUDGE)
    await valkey_client.delete(worker_live_key(WorkerClass.AUTOJUDGE, "judge-gone"))

    [row] = await list_workers(valkey_client, WorkerClass.AUTOJUDGE)
    assert row.online is False
    assert row.interactive_watchdog_seconds is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live_value",
    [
        "2026-09-19T12:00:00+00:00",  # legacy timestamp-only record
        json.dumps({"started_at": "2026-09-19T12:00:00+00:00"}),  # older autojudge
        json.dumps({"started_at": "2026-09-19T12:00:00+00:00", "interactive_watchdog_seconds": "60"}),
        json.dumps({"started_at": "2026-09-19T12:00:00+00:00", "interactive_watchdog_seconds": 60.5}),
        json.dumps({"started_at": "2026-09-19T12:00:00+00:00", "interactive_watchdog_seconds": True}),
        json.dumps({"started_at": "2026-09-19T12:00:00+00:00", "interactive_watchdog_seconds": 0}),
        json.dumps({"started_at": "2026-09-19T12:00:00+00:00", "interactive_watchdog_seconds": -5}),
        json.dumps({"started_at": "2026-09-19T12:00:00+00:00", "interactive_watchdog_seconds": None}),
        json.dumps([60]),
        "{not json",
    ],
)
async def test_unusable_watchdog_reads_as_unknown_against_real_valkey_db_15(
    valkey_client: Any, live_value: str
) -> None:
    """Missing or malformed values never raise; the live row simply reports no value."""
    await _publish(valkey_client, "judge-odd", None, worker_class=WorkerClass.AUTOJUDGE)
    await valkey_client.set(worker_live_key(WorkerClass.AUTOJUDGE, "judge-odd"), live_value)

    [row] = await list_workers(valkey_client, WorkerClass.AUTOJUDGE)
    assert row.online is True
    assert row.interactive_watchdog_seconds is None


@pytest.mark.asyncio
async def test_prune_still_parses_records_carrying_the_watchdog_against_real_valkey_db_15(
    valkey_client: Any,
) -> None:
    """The extra field leaves the timestamp contract of registry cleanup intact."""
    await _publish(valkey_client, "judge-fresh", 60, worker_class=WorkerClass.AUTOJUDGE)
    await publish_worker_presence(
        valkey_client,
        worker_class=WorkerClass.AUTOJUDGE,
        worker_id="judge-stale",
        started_at=_STARTED - timedelta(days=30),
        ttl_seconds=60,
        observed_at=_STARTED - timedelta(days=30),
        interactive_watchdog_seconds=60,
    )
    await valkey_client.delete(worker_live_key(WorkerClass.AUTOJUDGE, "judge-stale"))

    removed = await prune_stale_workers(valkey_client, worker_class=WorkerClass.AUTOJUDGE, now=_STARTED)

    assert removed == 1
    assert [row.worker_id for row in await list_workers(valkey_client, WorkerClass.AUTOJUDGE)] == ["judge-fresh"]


class _RecordingClient:
    """Captures heartbeat payloads and stops the loop after the first one."""

    def __init__(self, stop_event: asyncio.Event) -> None:
        self.stop_event = stop_event
        self.payloads: list[str] = []

    async def eval(self, script: str, numkeys: int, *args: str) -> int:
        """Record the heartbeat payload and request shutdown."""
        self.payloads.append(args[3])
        self.stop_event.set()
        return 1


@pytest.mark.asyncio
async def test_presence_loop_forwards_the_watchdog() -> None:
    """The heartbeat loop publishes the value it was started with."""
    stop_event = asyncio.Event()
    client = _RecordingClient(stop_event)

    await worker_presence_loop(
        client,
        worker_class=WorkerClass.AUTOJUDGE,
        worker_id="judge-1",
        started_at=_STARTED,
        interval_seconds=0.01,
        ttl_seconds=60,
        stop_event=stop_event,
        interactive_watchdog_seconds=45,
    )

    assert json.loads(client.payloads[0])["interactive_watchdog_seconds"] == 45
