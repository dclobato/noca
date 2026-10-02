#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Bounded wait for a content-addressed PDF from the renderer worker."""

from __future__ import annotations

import asyncio
from pathlib import Path

import anyio

from shared.services.render_queue import RenderQueueUnavailableError, enqueue_render, render_error
from shared.services.render_spool import RenderJobSpec, RenderSpool
from shared.services.valkey_service import ValkeyRuntime

_MAX_WAIT_SECONDS = 30
_POLL_INTERVAL_SECONDS = 1


class RenderPdfError(RuntimeError):
    """Raised when the renderer cannot provide a PDF within the HTTP budget."""


async def ensure_render_pdf(
    runtime: ValkeyRuntime,
    spool: RenderSpool,
    spec: RenderJobSpec,
    *,
    ttl_seconds: int,
    label: str = "PDF",
) -> Path:
    """Return a cached PDF or enqueue and await one bounded renderer attempt.

    Args:
        runtime: Producer's Valkey runtime.
        spool: Filesystem shared with the renderer.
        spec: Normalized print job.
        ttl_seconds: Queue deadline; the HTTP wait is capped at 30 seconds.
        label: User-facing document name used in failure messages.

    Returns:
        The immutable, integrity-checked PDF path.

    Raises:
        RenderPdfError: On a queue outage, rendering failure, or timeout. A
            timeout preserves the queued attempt for a later cache hit.
    """
    render_hash = spec.render_hash
    cached = await anyio.to_thread.run_sync(spool.cached_pdf, render_hash)
    if cached is not None:
        return cached
    try:
        async with asyncio.timeout(min(ttl_seconds, _MAX_WAIT_SECONDS)):
            await anyio.to_thread.run_sync(spool.materialize, spec)
            await enqueue_render(runtime, render_hash, ttl_seconds=ttl_seconds)
            while True:
                cached = await anyio.to_thread.run_sync(spool.cached_pdf, render_hash)
                if cached is not None:
                    return cached
                if await render_error(runtime, render_hash):
                    raise RenderPdfError(f"The {label} could not be rendered. Please try again.")
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    except RenderQueueUnavailableError as exc:
        raise RenderPdfError("PDF rendering is temporarily unavailable. Please try again.") from exc
    except TimeoutError as exc:
        raise RenderPdfError(f"The {label} is still being generated. Please try again shortly.") from exc
