#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The renderer's job step against a real Valkey and a temporary spool (#19).

Contract: a rendered job is published, its marker cleared, and its directory
discarded; an already-cached job costs no render; an attempt past its deadline
(or superseded by a retry) is skipped without launching Chromium; a failure
leaves a note and no PDF, unless a newer attempt owns the job; a requested
footer is stamped, with page numbers only past one page.
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest
import valkey.asyncio as aivalkey
from pypdf import PdfReader, PdfWriter

from renderer.browser import RenderError
from renderer.worker import JobOutcome, _prune_loop, _with_footer, process_job
from shared.services.render_queue import dequeue_render, enqueue_render, marker_key, render_error, render_pending
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate, SpoolPruneResult
from shared.services.valkey_service import ValkeyRuntime

pytestmark = pytest.mark.asyncio

SPEC = RenderJobSpec(RenderTemplate.DOCUMENT, markdown="# Rules")


class _FakePrinter:
    def __init__(self, *, fail: bool = False) -> None:
        self.pages: list[str] = []
        self.fail = fail

    async def print_page(self, html: str) -> bytes:
        self.pages.append(html)
        if self.fail:
            raise RenderError("Markdown rendering failed: boom")
        return b"%PDF-1.7 rendered"


def _runtime(client: aivalkey.Valkey) -> ValkeyRuntime:
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:6379/15", healthcheck_interval_s=60)
    runtime._client = client  # type: ignore[assignment]
    runtime._is_available = True
    return runtime


async def _queued(runtime: ValkeyRuntime, spool: RenderSpool) -> tuple[str, str]:
    """Materialize and enqueue SPEC; return its hash and the dequeued queue entry."""
    render_hash = spool.materialize(SPEC)
    await enqueue_render(runtime, render_hash, ttl_seconds=60)
    entry = await dequeue_render(runtime)
    assert entry is not None
    return render_hash, entry


async def test_rendered_job_is_published_and_settled(valkey_client: aivalkey.Valkey, tmp_path: Path) -> None:
    runtime, spool, printer = _runtime(valkey_client), RenderSpool(tmp_path), _FakePrinter()
    render_hash, entry = await _queued(runtime, spool)

    outcome = await process_job(entry, runtime, spool, printer, error_ttl_seconds=60)  # type: ignore[arg-type]

    assert outcome is JobOutcome.RENDERED
    assert len(printer.pages) == 1 and "# Rules" in printer.pages[0]
    assert spool.cached_pdf(render_hash) is not None
    assert not spool.job_dir(render_hash).exists()
    assert not await render_pending(runtime, render_hash)


async def test_cached_job_costs_no_render(valkey_client: aivalkey.Valkey, tmp_path: Path) -> None:
    runtime, spool, printer = _runtime(valkey_client), RenderSpool(tmp_path), _FakePrinter()
    render_hash, entry = await _queued(runtime, spool)
    spool.publish_pdf(render_hash, b"%PDF-1.7 earlier")

    outcome = await process_job(entry, runtime, spool, printer, error_ttl_seconds=60)  # type: ignore[arg-type]

    assert outcome is JobOutcome.CACHED
    assert printer.pages == []
    assert not await render_pending(runtime, render_hash)


async def test_job_past_its_deadline_is_skipped(valkey_client: aivalkey.Valkey, tmp_path: Path) -> None:
    runtime, spool, printer = _runtime(valkey_client), RenderSpool(tmp_path), _FakePrinter()
    render_hash = spool.materialize(SPEC)
    entry = f"{render_hash}:never-enqueued"  # no live marker for this attempt

    outcome = await process_job(entry, runtime, spool, printer, error_ttl_seconds=60)  # type: ignore[arg-type]

    assert outcome is JobOutcome.EXPIRED
    assert printer.pages == []
    assert spool.job_dir(render_hash).is_dir()


async def test_failure_leaves_a_note_and_no_pdf(valkey_client: aivalkey.Valkey, tmp_path: Path) -> None:
    runtime, spool, printer = _runtime(valkey_client), RenderSpool(tmp_path), _FakePrinter(fail=True)
    render_hash, entry = await _queued(runtime, spool)

    outcome = await process_job(entry, runtime, spool, printer, error_ttl_seconds=60)  # type: ignore[arg-type]

    assert outcome is JobOutcome.FAILED
    assert spool.cached_pdf(render_hash) is None
    assert await render_error(runtime, render_hash) == "Markdown rendering failed: boom"
    assert not await render_pending(runtime, render_hash)


async def test_missing_job_directory_fails_cleanly(valkey_client: aivalkey.Valkey, tmp_path: Path) -> None:
    runtime, spool, printer = _runtime(valkey_client), RenderSpool(tmp_path), _FakePrinter()
    await enqueue_render(runtime, SPEC.render_hash, ttl_seconds=60)
    entry = await dequeue_render(runtime)
    assert entry is not None

    outcome = await process_job(entry, runtime, spool, printer, error_ttl_seconds=60)  # type: ignore[arg-type]

    assert outcome is JobOutcome.FAILED
    assert printer.pages == []
    assert await render_error(runtime, SPEC.render_hash) is not None


async def test_malformed_hash_is_discarded(valkey_client: aivalkey.Valkey, tmp_path: Path) -> None:
    outcome = await process_job(
        "../../etc",
        _runtime(valkey_client),
        RenderSpool(tmp_path),
        _FakePrinter(),
        error_ttl_seconds=60,  # type: ignore[arg-type]
    )
    assert outcome is JobOutcome.MALFORMED


async def test_a_stale_failure_does_not_touch_a_retry(valkey_client: aivalkey.Valkey, tmp_path: Path) -> None:
    """The first attempt's deadline passes mid-render, an admin retries, then the first attempt fails."""
    runtime, spool = _runtime(valkey_client), RenderSpool(tmp_path)
    render_hash, stale_entry = await _queued(runtime, spool)

    class _SlowFailingPrinter(_FakePrinter):
        async def print_page(self, html: str) -> bytes:
            await valkey_client.delete(marker_key(render_hash))  # the deadline passes
            await enqueue_render(runtime, render_hash, ttl_seconds=60)  # the admin retries
            raise RenderError("Chromium crashed")

    outcome = await process_job(stale_entry, runtime, spool, _SlowFailingPrinter(), error_ttl_seconds=60)  # type: ignore[arg-type]

    assert outcome is JobOutcome.FAILED
    assert await render_pending(runtime, render_hash), "the retry lost its marker"
    assert await render_error(runtime, render_hash) is None, "the stale failure landed on the retry"

    retry_entry = await dequeue_render(runtime)
    assert retry_entry is not None
    retried = await process_job(retry_entry, runtime, spool, _FakePrinter(), error_ttl_seconds=60)  # type: ignore[arg-type]
    assert retried is JobOutcome.RENDERED
    assert not await render_pending(runtime, render_hash)


async def test_a_superseded_attempt_is_skipped(valkey_client: aivalkey.Valkey, tmp_path: Path) -> None:
    runtime, spool, printer = _runtime(valkey_client), RenderSpool(tmp_path), _FakePrinter()
    render_hash, stale_entry = await _queued(runtime, spool)
    await valkey_client.delete(marker_key(render_hash))
    await enqueue_render(runtime, render_hash, ttl_seconds=60)

    outcome = await process_job(stale_entry, runtime, spool, printer, error_ttl_seconds=60)  # type: ignore[arg-type]

    assert outcome is JobOutcome.EXPIRED
    assert printer.pages == []
    assert await render_pending(runtime, render_hash)


@pytest.mark.parametrize(("days", "expected"), [(30, 30 * 86400), (0, None)])
async def test_prune_loop_prunes_at_startup_with_the_configured_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, days: int, expected: int | None
) -> None:
    stop = asyncio.Event()
    calls: list[float | None] = []

    def prune(self: RenderSpool, *, cache_max_age_seconds: float | None) -> SpoolPruneResult:
        calls.append(cache_max_age_seconds)
        stop.set()
        return SpoolPruneResult(pdfs=1)

    monkeypatch.setattr(RenderSpool, "prune", prune)
    await asyncio.wait_for(_prune_loop(RenderSpool(tmp_path), stop, cache_max_age_days=days), timeout=5)
    assert calls == [expected]


async def test_a_failing_prune_does_not_stop_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stop = asyncio.Event()
    calls = 0

    def prune(self: RenderSpool, *, cache_max_age_seconds: float | None) -> SpoolPruneResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("spool unavailable")
        stop.set()
        return SpoolPruneResult()

    monkeypatch.setattr(RenderSpool, "prune", prune)
    loop = _prune_loop(RenderSpool(tmp_path), stop, cache_max_age_days=1, interval_seconds=0.01)
    await asyncio.wait_for(loop, timeout=5)
    assert calls == 2


def _blank_pdf(pages: int) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595.276, height=841.89)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize(("pages", "numbered"), [(1, False), (3, True)])
async def test_footer_numbers_pages_only_past_one_page(pages: int, numbered: bool) -> None:
    spec = RenderJobSpec(RenderTemplate.PROBLEM, footer_credit="Powered by NOCA v1.0", number_pages=True)

    texts = [page.extract_text() for page in PdfReader(io.BytesIO(_with_footer(_blank_pdf(pages), spec))).pages]

    assert all("Powered by NOCA v1.0" in text for text in texts)
    assert all(text.endswith(str(number)) == numbered for number, text in enumerate(texts, start=1))


async def test_a_job_without_footer_is_published_as_printed() -> None:
    assert _with_footer(b"%PDF-1.7 rendered", SPEC) == b"%PDF-1.7 rendered"
