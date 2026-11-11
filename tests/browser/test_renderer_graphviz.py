#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Graphviz diagrams in renderer PDFs (#374).

The print page runs the real pipeline in an offline Chromium, so the Graphviz
worker and Viz.js come from the renderer's allowlisted asset roots. A diagram
must never cost the PDF: with a worker that never starts, or one that lays out
every diagram slowly, the page's Graphviz deadline turns the remaining diagrams
into source-and-note fallbacks and the job still prints inside its budget. The
worker is replaced by a stub through the renderer's asset resolution.
"""

from __future__ import annotations

import io
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from playwright.async_api import BrowserContext, Page
from pypdf import PdfReader

import renderer.browser as renderer_browser
from renderer.browser import PdfPrinter
from renderer.page import RENDER_ORIGIN, build_page
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from tests.browser.test_renderer_pdf import printer  # noqa: F401

pytestmark = pytest.mark.asyncio

_NOTE = "Diagram could not be drawn."
_WORKER_URL = f"{RENDER_ORIGIN}/static/js/noca-graphviz-worker.js"
_VIZ_URL = f"{RENDER_ORIGIN}/static/vendor/viz-global.js"
_NEVER_READY = "self.onmessage = () => {};"
# Ready at once, then answers each layout after 4 s with a small SVG.
_SLOW = """
self.onmessage = (event) => {
  if (event.data.type === 'init') { self.postMessage({type: 'ready'}); return; }
  setTimeout(() => self.postMessage({type: 'result', id: event.data.id, status: 'success', errors: [],
    svg: '<svg xmlns="http://www.w3.org/2000/svg" width="80pt" height="20pt"><text y="15">slowok</text></svg>'}),
    4000);
};
"""


def _observe_requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every request of the print context, the worker's own included."""
    requests: list[str] = []
    original = BrowserContext.new_page

    async def observe_page(context: BrowserContext) -> Page:
        context.on("request", lambda request: requests.append(request.url))
        return await original(context)

    monkeypatch.setattr(BrowserContext, "new_page", observe_page)
    return requests


def _stub_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str) -> None:
    """Serve ``source`` in place of the real Graphviz worker."""
    stub = tmp_path / "noca-graphviz-worker.js"
    stub.write_text(source, encoding="utf-8")
    original: Callable = renderer_browser.resolve_asset

    def resolve(url: str) -> tuple[Path, str] | None:
        if url.split("?", 1)[0] == _WORKER_URL:
            return stub, "text/javascript; charset=utf-8"
        return original(url)

    monkeypatch.setattr(renderer_browser, "resolve_asset", resolve)


async def _print(printer: PdfPrinter, markdown: str) -> str:  # noqa: F811
    """Print a document job and return the text of every page."""
    pdf = await printer.print_page(build_page(RenderJobSpec(RenderTemplate.DOCUMENT, markdown=markdown)))
    return " ".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)


def _diagrams(count: int) -> str:
    """Return ``count`` distinct small DOT blocks."""
    return "\n\n".join(f"```dot\ndigraph {{ Node{index}a -> Node{index}b }}\n```" for index in range(count))


async def test_a_diagram_prints_offline(printer: PdfPrinter, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Node labels reach the PDF; the worker and Viz.js load from the render origin only."""
    requests = _observe_requests(monkeypatch)
    text = await _print(printer, "# Graph\n\n```dot\ndigraph { Alpha -> Beta }\n```")
    assert "Alpha" in text and "Beta" in text and "digraph" not in text
    assert requests and all(url.startswith(RENDER_ORIGIN + "/") for url in requests)
    assert _WORKER_URL in requests and _VIZ_URL in requests


async def test_invalid_dot_prints_source_and_note(printer: PdfPrinter) -> None:  # noqa: F811
    """An invalid diagram prints as source with the short note, and the job succeeds."""
    text = await _print(printer, "# Graph\n\n```dot\ndigraph { Alpha -> \n```\n\nAfter the diagram.")
    assert "digraph { Alpha ->" in text
    assert _NOTE in text and "After the diagram." in text


async def test_a_worker_that_never_starts_cannot_fail_the_pdf(
    printer: PdfPrinter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A stalled worker uses up the page deadline; every diagram falls back and the PDF still prints."""
    _stub_worker(monkeypatch, tmp_path, _NEVER_READY)
    started = time.monotonic()
    text = await _print(printer, "# Graphs\n\n" + _diagrams(3) + "\n\nThe end.")
    elapsed = time.monotonic() - started
    assert text.count(_NOTE) == 3 and "The end." in text
    assert elapsed < 25, f"Graphviz must leave the renderer time to print; took {elapsed:.1f} s"


async def test_slow_layouts_stop_at_the_page_deadline(
    printer: PdfPrinter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Layouts of 4 s each draw until the 15 s deadline; the rest fall back and the PDF prints."""
    _stub_worker(monkeypatch, tmp_path, _SLOW)
    started = time.monotonic()
    text = await _print(printer, "# Graphs\n\n" + _diagrams(5) + "\n\nThe end.")
    elapsed = time.monotonic() - started
    assert text.count("slowok") == 3
    assert text.count(_NOTE) == 2 and "The end." in text
    assert elapsed < 25, f"Graphviz must leave the renderer time to print; took {elapsed:.1f} s"
