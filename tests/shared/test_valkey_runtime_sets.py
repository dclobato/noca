#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Published-set reads and atomic replacement report storage outages distinctly."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from valkey.asyncio.connection import Connection
from valkey.exceptions import ConnectionError

from shared.services.valkey_service import ValkeyRuntime
from shared.services.valkey_service.key_values import SetMembership


def runtime_with(client: Any) -> ValkeyRuntime:
    """Build an unstarted runtime around a given client."""
    runtime = ValkeyRuntime(valkey_url="valkey://localhost:6379/15", healthcheck_interval_s=5)
    runtime._client = client
    return runtime


@pytest.mark.asyncio
async def test_unavailable_storage_is_distinct_from_missing_data() -> None:
    """No caller should mistake an outage for an empty or published set."""
    runtime = runtime_with(None)
    assert await runtime.read_set_membership("s", "t", ["a.com"]) is None
    assert await runtime.set_cardinality("s") is None
    assert (
        await runtime.replace_set("s", ["a.com"], staging_key="g", stamp_key="t", stamp="1", staging_ttl_seconds=60)
        is False
    )

    client = MagicMock()
    pipe = MagicMock()
    pipe.execute = AsyncMock(side_effect=ConnectionError("unavailable"))
    client.pipeline.return_value = pipe
    client.scard = AsyncMock(side_effect=ConnectionError("unavailable"))
    runtime = runtime_with(client)
    assert await runtime.read_set_membership("s", "t", ["a.com"]) is None
    assert await runtime.set_cardinality("s") is None
    assert (
        await runtime.replace_set("s", ["a.com"], staging_key="g", stamp_key="t", stamp="1", staging_ttl_seconds=60)
        is False
    )


@pytest.mark.asyncio
async def test_membership_reads_against_valkey(valkey_client: Any) -> None:
    """Stamp, presence, and per-value membership come back in request order."""
    runtime = runtime_with(valkey_client)
    assert await runtime.read_set_membership("test:set", "test:stamp", ["a.com"]) == SetMembership(
        stamp=None, set_present=False, members=[False]
    )
    assert await runtime.set_cardinality("test:set") == 0
    await valkey_client.sadd("test:set", "a.com", "b.com")
    await valkey_client.set("test:stamp", "123.5")
    assert await runtime.read_set_membership("test:set", "test:stamp", ["x.a.com", "a.com", "b.com"]) == SetMembership(
        stamp="123.5", set_present=True, members=[False, True, True]
    )
    assert await runtime.set_cardinality("test:set") == 2


@pytest.mark.asyncio
async def test_replacement_swaps_set_and_stamp_without_expiry(valkey_client: Any) -> None:
    """The new set replaces the old one entirely, persists, and leaves no staging key."""
    runtime = runtime_with(valkey_client)
    await valkey_client.sadd("test:set", "old.com")
    members = [f"d{index}.com" for index in range(25_000)]
    published = await runtime.replace_set(
        "test:set", members, staging_key="test:staging", stamp_key="test:stamp", stamp="42.0", staging_ttl_seconds=60
    )
    assert published is True
    assert await valkey_client.scard("test:set") == 25_000
    assert await valkey_client.sismember("test:set", "old.com") == 0
    assert await valkey_client.get("test:stamp") == "42.0"
    assert await valkey_client.ttl("test:set") == -1
    assert await valkey_client.ttl("test:stamp") == -1
    assert await valkey_client.exists("test:staging") == 0


@pytest.mark.asyncio
async def test_interrupted_upload_leaves_no_staging_set(valkey_client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A disconnect mid-upload must not leave a partial staging set without expiry."""
    original = Connection.send_packed_command

    async def interrupted(self: Connection, command: Any, check_health: bool = True) -> None:
        chunks = [command] if isinstance(command, bytes | str) else list(command)
        payload = b"".join(chunk.encode() if isinstance(chunk, str) else bytes(chunk) for chunk in chunks)
        if b"test:staging" not in payload:
            await original(self, command, check_health)
            return
        await original(self, [payload[: len(payload) // 2]], check_health)
        await asyncio.sleep(0.2)  # Let the server consume every complete command it received.
        await self.disconnect()
        raise ConnectionError("injected disconnect during upload")

    runtime = runtime_with(valkey_client)
    await valkey_client.sadd("test:set", "old.com")
    monkeypatch.setattr(Connection, "send_packed_command", interrupted)
    published = await runtime.replace_set(
        "test:set",
        [f"d{index}.com" for index in range(25_000)],
        staging_key="test:staging",
        stamp_key="test:stamp",
        stamp="42.0",
        staging_ttl_seconds=60,
    )
    monkeypatch.undo()
    assert published is False
    assert await valkey_client.exists("test:staging") == 0
    assert set(await valkey_client.smembers("test:set")) == {"old.com"}
    assert await valkey_client.get("test:stamp") is None
