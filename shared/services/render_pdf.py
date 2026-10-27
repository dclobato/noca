#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Bounded wait for a content-addressed PDF from the renderer worker."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import anyio

from shared.services.render_queue import RenderQueueUnavailableError, enqueue_render, render_error
from shared.services.render_spool import RenderJobSpec, RenderSpool
from shared.services.valkey_service import ValkeyRuntime, WorkerClass, read_worker_availability

_MAX_WAIT_SECONDS = 30
_POLL_INTERVAL_SECONDS = 1
_PRESENCE_CHECK_TIMEOUT_SECONDS = 1
_UNAVAILABLE_MESSAGE = "PDF rendering is temporarily unavailable. Please try again."

logger = logging.getLogger(__name__)


class RenderPdfError(RuntimeError):
    """Raised when the renderer cannot provide a PDF within the HTTP budget."""


async def _require_renderer(runtime: ValkeyRuntime, label: str) -> None:
    """Refuse generation for absent or unknown workers, preserving the distinction.

    Unknown presence is an infrastructure failure, not proof of absent workers.
    Neither case accepts work that cannot currently be confirmed serviceable.
    """
    try:
        async with asyncio.timeout(_PRESENCE_CHECK_TIMEOUT_SECONDS):
            available = await read_worker_availability(runtime, WorkerClass.RENDERER)
    except TimeoutError:
        available = None
    if available is None:
        logger.warning("Could not determine renderer availability for %s", label)
        raise RenderPdfError(_UNAVAILABLE_MESSAGE)
    if not available:
        raise RenderPdfError(f"The {label} cannot be generated right now. Please try again shortly.")


async def ensure_render_pdf(
    runtime: ValkeyRuntime,
    spool: RenderSpool,
    spec: RenderJobSpec,
    *,
    ttl_seconds: int,
    label: str = "PDF",
) -> Path:
    """Return a cached PDF or check renderer presence before starting one attempt.

    Cache hits need no worker or Valkey. On a miss, confirmed absence and
    unknown presence both refuse generation before materialization/enqueue.
    The presence lookup has a one-second cap within the overall HTTP budget;
    the render wait remains bounded because a worker can disappear afterwards.

    Args:
        runtime: Producer's Valkey runtime.
        spool: Filesystem shared with the renderer.
        spec: Normalized print job.
        ttl_seconds: Queue deadline; the HTTP wait is capped at 30 seconds.
        label: User-facing document name used in failure messages.

    Returns:
        The immutable, integrity-checked PDF path.

    Raises:
        RenderPdfError: On absent/unknown renderers, a queue outage, rendering
            failure, or timeout. A timeout preserves any queued attempt for
            a later cache hit.
    """
    render_hash = spec.render_hash
    cached = await anyio.to_thread.run_sync(spool.cached_pdf, render_hash)
    if cached is not None:
        return cached
    waiting_for_pdf = False
    try:
        async with asyncio.timeout(min(ttl_seconds, _MAX_WAIT_SECONDS)):
            await _require_renderer(runtime, label)
            await anyio.to_thread.run_sync(spool.materialize, spec)
            await enqueue_render(runtime, render_hash, ttl_seconds=ttl_seconds)
            waiting_for_pdf = True
            while True:
                cached = await anyio.to_thread.run_sync(spool.cached_pdf, render_hash)
                if cached is not None:
                    return cached
                if await render_error(runtime, render_hash):
                    raise RenderPdfError(f"The {label} could not be rendered. Please try again.")
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    except RenderQueueUnavailableError as exc:
        raise RenderPdfError(_UNAVAILABLE_MESSAGE) from exc
    except TimeoutError as exc:
        if not waiting_for_pdf:
            logger.warning("PDF request timed out before the render wait for %s", label)
            raise RenderPdfError(_UNAVAILABLE_MESSAGE) from exc
        raise RenderPdfError(f"The {label} is still being generated. Please try again shortly.") from exc
