#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Presence queries distinguish absent workers from unavailable infrastructure."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import valkey.asyncio as aivalkey
from valkey.exceptions import ConnectionError as ValkeyConnectionError

from shared.services.valkey_service import (
    ValkeyRuntime,
    WorkerClass,
    mark_worker_offline,
    publish_worker_presence,
    read_worker_availability,
    worker_live_key,
    worker_registry_key,
)
from tests.shared.test_render_queue import _runtime


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "registry,markers,expected",
    [
        (None, None, None),
        ({}, None, False),
        ({"one": "metadata"}, None, None),
        ({"one": "metadata"}, [], None),
        ({"one": "metadata"}, [None, None], None),
        ({"one": "unparsed metadata"}, [None], False),
        ({"one": "metadata"}, [""], True),
        ({b"one": b"metadata"}, [b"live"], True),
        ({"one": "metadata", "two": "metadata"}, [None, None], False),
        ({"one": "metadata", "two": "metadata"}, [None, "live"], True),
        ({"one": "metadata", "two": "metadata"}, ["live", "live"], True),
    ],
)
async def test_presence_query_preserves_three_states(
    registry: dict[str | bytes, str | bytes] | None, markers: list[str | bytes | None] | None, expected: bool | None
) -> None:
    """Only successful reads of all relevant live keys establish absence."""
    client = AsyncMock()
    client.hgetall.return_value = registry
    client.mget.return_value = markers
    assert await read_worker_availability(client, WorkerClass.RENDERER) is expected
    client.hgetall.assert_awaited_once_with(worker_registry_key(WorkerClass.RENDERER))
    if registry:
        ids = [key.decode() if isinstance(key, bytes) else key for key in registry]
        client.mget.assert_awaited_once_with([worker_live_key(WorkerClass.RENDERER, key) for key in ids])
    else:
        client.mget.assert_not_awaited()
    client.hmget.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["hgetall", "mget"])
@pytest.mark.parametrize("runtime_wrapper", [False, True])
async def test_network_failure_is_unknown_for_raw_and_runtime_clients(operation: str, runtime_wrapper: bool) -> None:
    """The runtime's swallowed None and raw recoverable exceptions mean unknown."""
    client = AsyncMock()
    client.hgetall.return_value = {"one": "metadata"}
    client.mget.return_value = ["live"]
    getattr(client, operation).side_effect = ValkeyConnectionError("private endpoint")
    target = _runtime(client) if runtime_wrapper else client
    assert await read_worker_availability(target, WorkerClass.RENDERER) is None


@pytest.mark.asyncio
async def test_missing_runtime_client_is_unknown_and_advisory_flag_is_not_authoritative() -> None:
    """Missing clients are not empty registries, and a stale flag cannot veto a live read."""
    runtime = ValkeyRuntime(valkey_url="redis://localhost/15", healthcheck_interval_s=60)
    assert await read_worker_availability(runtime, WorkerClass.RENDERER) is None
    client = AsyncMock()
    client.hgetall.return_value = {"one": "metadata"}
    client.mget.return_value = ["live"]
    runtime._client = client
    assert runtime.is_available is False
    assert await read_worker_availability(runtime, WorkerClass.RENDERER) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError("programming error"), asyncio.CancelledError()])
async def test_presence_errors_do_not_mask_bugs_or_cancellation(error: BaseException) -> None:
    """Only recoverable infrastructure exceptions become unknown presence."""
    client = AsyncMock()
    client.hgetall.side_effect = error
    with pytest.raises(type(error)):
        await read_worker_availability(client, WorkerClass.RENDERER)


@pytest.mark.asyncio
async def test_multiple_renderers_and_expiry_use_the_existing_presence_contract(valkey_client: aivalkey.Valkey) -> None:
    """Live TTL markers, not registry timestamps, establish replica availability."""
    runtime = _runtime(valkey_client)
    assert await read_worker_availability(runtime, WorkerClass.RENDERER) is False
    for worker_id in ["one", "two"]:
        await publish_worker_presence(
            runtime,
            worker_class=WorkerClass.RENDERER,
            worker_id=worker_id,
            started_at=datetime.now(UTC),
            ttl_seconds=60,
        )
    assert await read_worker_availability(runtime, WorkerClass.RENDERER) is True
    await mark_worker_offline(runtime, worker_class=WorkerClass.RENDERER, worker_id="one")
    assert await read_worker_availability(runtime, WorkerClass.RENDERER) is True
    # Expire the other live marker deterministically without sleeping for its TTL.
    await valkey_client.pexpireat(worker_live_key(WorkerClass.RENDERER, "two"), 1)
    assert await read_worker_availability(runtime, WorkerClass.RENDERER) is False
    assert await valkey_client.hlen(worker_registry_key(WorkerClass.RENDERER)) == 2
