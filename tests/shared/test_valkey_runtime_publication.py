#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Atomic publication and lightweight presence checks report storage outages."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from valkey.exceptions import ConnectionError

from shared.services.valkey_service import ValkeyRuntime


@pytest.mark.asyncio
async def test_publication_is_one_atomic_mset() -> None:
    """Version and payload must be handed to Valkey together without expiry."""
    runtime = ValkeyRuntime(valkey_url="valkey://localhost:6379/15", healthcheck_interval_s=5)
    runtime._client = AsyncMock()
    assert await runtime.set_many({"snapshot": "domains", "version": "v1"}) is True
    runtime._client.mset.assert_awaited_once_with({"snapshot": "domains", "version": "v1"})


@pytest.mark.asyncio
async def test_unavailable_storage_is_distinct_from_success_or_missing_key() -> None:
    """No caller should mistake a failed write for a published version."""
    runtime = ValkeyRuntime(valkey_url="valkey://localhost:6379/15", healthcheck_interval_s=5)
    assert await runtime.set_many({"snapshot": "domains"}) is False
    assert await runtime.exists("snapshot") is None
    runtime._client = AsyncMock()
    runtime._client.mset.side_effect = ConnectionError("unavailable")
    runtime._client.exists.side_effect = ConnectionError("unavailable")
    assert await runtime.set_many({"snapshot": "domains"}) is False
    assert await runtime.exists("snapshot") is None
    runtime._client.exists.side_effect = None
    runtime._client.exists.return_value = 0
    assert await runtime.exists("snapshot") is False
    runtime._client.exists.return_value = 1
    assert await runtime.exists("snapshot") is True


@pytest.mark.asyncio
async def test_persistent_publication_against_valkey(valkey_client: object) -> None:
    """The actual Valkey command publishes both persistent keys."""
    runtime = ValkeyRuntime(valkey_url="valkey://localhost:6379/15", healthcheck_interval_s=5)
    runtime._client = valkey_client  # type: ignore[assignment]
    assert await runtime.set_many({"test:snapshot": "domains", "test:version": "v1"}) is True
    assert await runtime.mget(["test:snapshot", "test:version"]) == ["domains", "v1"]
    assert await runtime.exists("test:snapshot") is True
    assert await runtime.exists("test:missing") is False
