#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Cache-first PDF generation, early refusal, lookup budgets, and worker races."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from shared.services import render_pdf as pdf
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from shared.services.valkey_service import WorkerClass


@pytest.fixture
def spec() -> RenderJobSpec:
    """Provide one normalized job for real spool cache checks."""
    return RenderJobSpec(RenderTemplate.DOCUMENT, markdown="# Printable")


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, None])
async def test_cached_pdf_needs_neither_presence_nor_queue(
    tmp_path: Path, spec: RenderJobSpec, available: bool | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid cache hit remains usable during worker or Valkey outages."""
    spool = RenderSpool(tmp_path)
    cached = spool.publish_pdf(spec.render_hash, b"%PDF-cached")
    presence = AsyncMock(return_value=available)
    enqueue = AsyncMock()
    monkeypatch.setattr(pdf, "read_worker_availability", presence)
    monkeypatch.setattr(pdf, "enqueue_render", enqueue)
    assert await pdf.ensure_render_pdf(AsyncMock(), spool, spec, ttl_seconds=60) == cached
    presence.assert_not_awaited()
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, None])
async def test_presence_refusal_does_not_materialize_enqueue_poll_or_sleep(
    tmp_path: Path,
    spec: RenderJobSpec,
    available: bool | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The gate has distinct safe failures and does no render work on refusal."""
    spool = RenderSpool(tmp_path)
    materialize = Mock(wraps=spool.materialize)
    presence = AsyncMock(return_value=available)
    enqueue, error, sleep = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(RenderSpool, "materialize", materialize)
    monkeypatch.setattr(pdf, "read_worker_availability", presence)
    monkeypatch.setattr(pdf, "enqueue_render", enqueue)
    monkeypatch.setattr(pdf, "render_error", error)
    monkeypatch.setattr(pdf, "asyncio", SimpleNamespace(timeout=asyncio.timeout, sleep=sleep))
    with pytest.raises(pdf.RenderPdfError) as caught:
        await pdf.ensure_render_pdf(AsyncMock(), spool, spec, ttl_seconds=60, label="report PDF")
    expected = (
        "The report PDF cannot be generated right now. Please try again shortly."
        if available is False
        else "PDF rendering is temporarily unavailable. Please try again."
    )
    assert str(caught.value) == expected
    presence.assert_awaited_once()
    assert presence.await_args.args[1] is WorkerClass.RENDERER
    materialize.assert_not_called()
    enqueue.assert_not_awaited()
    error.assert_not_awaited()
    sleep.assert_not_awaited()
    assert not spool.jobs_dir.exists()
    if available is None:
        assert "Could not determine renderer availability" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("workers", [1, 2])
async def test_live_replicas_allow_generation_once(
    tmp_path: Path, spec: RenderJobSpec, workers: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One or several live replicas permit the same normal queue/cache flow."""
    runtime = AsyncMock()
    runtime.hgetall.return_value = {f"worker-{index}": "metadata" for index in range(workers)}
    runtime.mget.return_value = ["live"] * workers
    spool = RenderSpool(tmp_path)

    async def enqueue(*args: object, **kwargs: object) -> bool:
        """Simulate a worker publishing a PDF for a materialized job."""
        assert spool.load_job(spec.render_hash).render_hash == spec.render_hash
        spool.publish_pdf(spec.render_hash, b"%PDF-rendered")
        return True

    queued = AsyncMock(side_effect=enqueue)
    monkeypatch.setattr(pdf, "enqueue_render", queued)
    path = await pdf.ensure_render_pdf(runtime, spool, spec, ttl_seconds=60)
    assert path.read_bytes() == b"%PDF-rendered"
    runtime.hgetall.assert_awaited_once()
    runtime.mget.assert_awaited_once()
    queued.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("outer_expires", [False, True])
async def test_presence_timeout_does_not_claim_the_pdf_is_queued(
    tmp_path: Path, spec: RenderJobSpec, outer_expires: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both the lookup cap and a shorter overall budget refuse without a job."""

    async def stalled_read(*args: object) -> bool:
        """Wait for cancellation so the zero-duration budget expires on an await."""
        await asyncio.Future()
        return True

    monkeypatch.setattr(pdf, "read_worker_availability", stalled_read)
    if not outer_expires:
        monkeypatch.setattr(pdf, "_PRESENCE_CHECK_TIMEOUT_SECONDS", 0)
    spool = RenderSpool(tmp_path)
    with pytest.raises(pdf.RenderPdfError, match="PDF rendering is temporarily unavailable"):
        await pdf.ensure_render_pdf(AsyncMock(), spool, spec, ttl_seconds=0 if outer_expires else 60)
    assert not spool.jobs_dir.exists()


@pytest.mark.asyncio
async def test_presence_cap_is_nested_in_the_existing_total_budget(
    tmp_path: Path, spec: RenderJobSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lookup time consumes the original 30-second budget instead of extending it."""
    events: list[tuple[str, int]] = []

    @asynccontextmanager
    async def budget(seconds: int) -> AsyncIterator[None]:
        """Record nested deadline scopes without waiting for real time to pass."""
        events.append(("enter", seconds))
        try:
            yield
        finally:
            events.append(("exit", seconds))

    monkeypatch.setattr(pdf, "asyncio", SimpleNamespace(timeout=budget))
    monkeypatch.setattr(pdf, "read_worker_availability", AsyncMock(return_value=False))
    with pytest.raises(pdf.RenderPdfError):
        await pdf.ensure_render_pdf(AsyncMock(), RenderSpool(tmp_path), spec, ttl_seconds=60)
    assert events == [("enter", 30), ("enter", 1), ("exit", 1), ("exit", 30)]


@pytest.mark.asyncio
async def test_worker_disappearing_after_check_keeps_the_render_wait_and_attempt(
    tmp_path: Path, spec: RenderJobSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Successful presence is advisory; later failure still uses the render timeout."""
    spool = RenderSpool(tmp_path)
    runtime = AsyncMock()
    runtime.hgetall.return_value = {"worker": "metadata"}
    runtime.mget.return_value = ["live"]

    async def enqueue(*args: object, **kwargs: object) -> bool:
        """The live worker goes offline just after the presence check."""
        runtime.mget.return_value = [None]
        return True

    queued = AsyncMock(side_effect=enqueue)
    sleep = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(pdf, "enqueue_render", queued)
    monkeypatch.setattr(pdf, "render_error", AsyncMock(return_value=None))
    # Expire the render wait deterministically on its first sleep, with no real delay.
    monkeypatch.setattr(pdf, "asyncio", SimpleNamespace(timeout=asyncio.timeout, sleep=sleep))
    with pytest.raises(pdf.RenderPdfError, match="still being generated"):
        await pdf.ensure_render_pdf(runtime, spool, spec, ttl_seconds=60)
    queued.assert_awaited_once()
    runtime.mget.assert_awaited_once()
    sleep.assert_awaited_once()
    assert spool.load_job(spec.render_hash).render_hash == spec.render_hash
