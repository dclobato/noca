#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Render queue signalling against a real Valkey (#19, #269).

Contract: an enqueue mints an attempt token, sets the deadline marker to it,
and pushes ``hash:token`` once; a second enqueue while the marker lives is a
no-op; finishing settles only the attempt that owns the marker -- a stale
attempt can neither clear a retry's marker nor stamp its failure over it.
"""

from __future__ import annotations

import pytest
import valkey.asyncio as aivalkey

from shared.services.render_queue import (
    RENDER_PENDING_KEY,
    RenderAttempt,
    RenderQueueUnavailableError,
    attempt_is_current,
    dequeue_render,
    enqueue_render,
    finish_render,
    marker_key,
    render_error,
    render_pending,
    render_queue_size,
)
from shared.services.valkey_service import ValkeyRuntime

pytestmark = pytest.mark.asyncio

HASH = "a" * 64


def _runtime(client: aivalkey.Valkey) -> ValkeyRuntime:
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:6379/15", healthcheck_interval_s=60)
    runtime._client = client  # type: ignore[assignment]
    runtime._is_available = True
    return runtime


async def _dequeued(runtime: ValkeyRuntime) -> RenderAttempt:
    entry = await dequeue_render(runtime)
    assert entry is not None
    attempt = RenderAttempt.parse(entry)
    assert attempt is not None
    return attempt


async def test_enqueue_is_deduplicated_by_the_marker(valkey_client: aivalkey.Valkey) -> None:
    runtime = _runtime(valkey_client)

    assert await enqueue_render(runtime, HASH, ttl_seconds=60) is True
    assert await enqueue_render(runtime, HASH, ttl_seconds=60) is False

    [entry] = await valkey_client.lrange(RENDER_PENDING_KEY, 0, -1)
    token = await valkey_client.get(marker_key(HASH))
    assert entry == f"{HASH}:{token}"
    assert 0 < await valkey_client.ttl(marker_key(HASH)) <= 60
    assert await render_queue_size(runtime) == 1


async def test_dequeue_pops_in_fifo_order(valkey_client: aivalkey.Valkey) -> None:
    runtime = _runtime(valkey_client)
    await enqueue_render(runtime, "a" * 64, ttl_seconds=60)
    await enqueue_render(runtime, "b" * 64, ttl_seconds=60)

    assert (await _dequeued(runtime)).render_hash == "a" * 64
    assert (await _dequeued(runtime)).render_hash == "b" * 64
    assert await dequeue_render(runtime) is None


async def test_success_settles_the_current_attempt(valkey_client: aivalkey.Valkey) -> None:
    runtime = _runtime(valkey_client)
    await enqueue_render(runtime, HASH, ttl_seconds=60)
    attempt = await _dequeued(runtime)
    assert await attempt_is_current(runtime, attempt)

    assert await finish_render(runtime, attempt, error=None, error_ttl_seconds=60) is True

    assert not await render_pending(runtime, HASH)
    assert await render_error(runtime, HASH) is None


async def test_failure_note_is_cleared_by_a_retry(valkey_client: aivalkey.Valkey) -> None:
    runtime = _runtime(valkey_client)
    await enqueue_render(runtime, HASH, ttl_seconds=60)
    attempt = await _dequeued(runtime)

    await finish_render(runtime, attempt, error="boom", error_ttl_seconds=60)
    assert await render_error(runtime, HASH) == "boom"

    assert await enqueue_render(runtime, HASH, ttl_seconds=60) is True
    assert await render_error(runtime, HASH) is None


async def test_a_stale_attempt_cannot_settle_a_retry(valkey_client: aivalkey.Valkey) -> None:
    """The review's race: the first attempt's marker expires mid-render and an admin retries."""
    runtime = _runtime(valkey_client)
    await enqueue_render(runtime, HASH, ttl_seconds=60)
    stale = await _dequeued(runtime)
    await valkey_client.delete(marker_key(HASH))  # the deadline passes during the render
    await enqueue_render(runtime, HASH, ttl_seconds=60)  # the admin retries

    assert not await attempt_is_current(runtime, stale)
    assert await finish_render(runtime, stale, error="old failure", error_ttl_seconds=60) is False
    assert await finish_render(runtime, stale, error=None, error_ttl_seconds=60) is False

    assert await render_pending(runtime, HASH)
    assert await render_error(runtime, HASH) is None
    retry = await _dequeued(runtime)
    assert await attempt_is_current(runtime, retry)


@pytest.mark.parametrize("entry", ["", "abc", "abc:", ":token"])
async def test_malformed_entries_do_not_parse(entry: str) -> None:
    assert RenderAttempt.parse(entry) is None


async def test_enqueue_raises_when_valkey_is_down() -> None:
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:6379/15", healthcheck_interval_s=60)
    with pytest.raises(RenderQueueUnavailableError):
        await enqueue_render(runtime, HASH, ttl_seconds=60)
    assert await dequeue_render(runtime) is None
