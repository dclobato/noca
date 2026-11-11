#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``noca-markdown.js`` fetches Mermaid only for content that holds a diagram.

A minimal page loads the production pipeline scripts straight from the repository,
so these tests pin the loader itself: no download without a diagram, one download
however many diagrams, and a readable fallback when Mermaid cannot be had. Which
templates carry the vendor attribute is pinned separately by
``tests/shared/test_mermaid_on_demand_template_coupling.py``.
"""

import html
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Browser, ConsoleMessage, Page, Route

from tests.browser.test_editorial_ui import chromium  # noqa: F401

pytestmark = pytest.mark.asyncio

_ORIGIN = "https://mermaid-harness.noca.invalid"
_STATIC = Path(__file__).resolve().parents[2] / "shared" / "static"
_ROOTS = {"/static/vendor/": _STATIC / "vendor", "/static/js/": _STATIC / "js"}
_MERMAID = "/static/vendor/mermaid.tiny.min.js"
_VENDOR = ("marked.min.js", "purify.min.js", "katex.min.js", "auto-render.min.js")
_PIPELINE = ("markdown-directives.js", "noca-math-shield.js")
_DIAGRAM = "```mermaid\ngraph TD; Alpha-->Beta\n```"


def _document(sources: list[str], *, vendor_base: bool = True) -> str:
    """Return a page that renders each source through the real pipeline, like a template does."""
    scripts = [f'<script src="/static/vendor/{name}" defer></script>' for name in _VENDOR]
    scripts += [f'<script src="/static/js/{name}" defer></script>' for name in _PIPELINE]
    base = ' data-noca-vendor-base="/static/vendor/"' if vendor_base else ""
    scripts.append(f'<script src="/static/js/noca-markdown.js"{base} defer></script>')
    blocks = [
        f'<div class="noca-markdown" data-noca-markdown="src-{index}"></div>'
        f'<script id="src-{index}" type="text/plain">{html.escape(source)}</script>'
        for index, source in enumerate(sources)
    ]
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        + "".join(scripts)
        + "</head><body>"
        + "".join(blocks)
        + "</body></html>"
    )


async def _open(browser: Browser, document: str, *, block_mermaid: bool = False) -> tuple[Page, list[str], list[str]]:
    """Serve the page and the repository's assets; record requested paths and console warnings."""
    page = await browser.new_page()
    requests: list[str] = []
    warnings: list[str] = []

    async def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        requests.append(path)
        if path == "/":
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=document)
            return
        if block_mermaid and path == _MERMAID:
            await route.abort()
            return
        for prefix, root in _ROOTS.items():
            asset = root / path.removeprefix(prefix)
            if path.startswith(prefix) and asset.is_file():
                await route.fulfill(status=200, content_type="text/javascript", body=asset.read_bytes())
                return
        await route.abort()

    def record(message: ConsoleMessage) -> None:
        if message.type == "warning":
            warnings.append(message.text)

    page.on("console", record)
    await page.route("**/*", serve)
    await page.goto(_ORIGIN + "/", wait_until="networkidle")
    return page, requests, warnings


async def test_markdown_without_a_diagram_never_downloads_mermaid(chromium: Browser) -> None:  # noqa: F811
    """The common page pays nothing for diagrams it does not have."""
    page, requests, _ = await _open(chromium, _document(["**Bold** and $x^2$.", "| A |\n| - |\n| 1 |"]))
    try:
        await page.locator(".noca-markdown strong").wait_for()
        await page.locator(".noca-markdown .katex").first.wait_for()
        assert await page.locator(".noca-markdown table").count() == 1
        assert _MERMAID not in requests
    finally:
        await page.close()


async def test_diagrams_download_mermaid_once_and_render(chromium: Browser) -> None:  # noqa: F811
    """Three diagrams across two containers share a single download."""
    sources = [f"Intro\n\n{_DIAGRAM}", f"{_DIAGRAM}\n\nBetween\n\n{_DIAGRAM}"]
    page, requests, _ = await _open(chromium, _document(sources))
    try:
        await page.wait_for_function("document.querySelectorAll('.mermaid svg').length === 3")
        assert requests.count(_MERMAID) == 1
        assert await page.locator(".mermaid svg").first.evaluate("el => el.getBoundingClientRect().height > 50")
    finally:
        await page.close()


async def test_a_failed_download_keeps_the_source_and_the_rest_of_the_page(chromium: Browser) -> None:  # noqa: F811
    """Diagrams degrade to their source text, math still renders, and the failure is logged once."""
    sources = [f"**Kept** $x^2$\n\n{_DIAGRAM}", _DIAGRAM]
    page, requests, warnings = await _open(chromium, _document(sources), block_mermaid=True)
    try:
        await page.locator(".noca-markdown .katex").first.wait_for()
        await page.locator(".noca-markdown strong").wait_for()
        assert await page.locator("pre.mermaid").count() == 2
        assert "Alpha-->Beta" in (await page.locator("pre.mermaid").first.inner_text())
        assert await page.locator(".mermaid svg").count() == 0
        assert requests.count(_MERMAID) == 1
        assert len([text for text in warnings if "Mermaid unavailable" in text]) == 1
    finally:
        await page.close()


async def test_without_a_vendor_directory_nothing_is_fetched(chromium: Browser) -> None:  # noqa: F811
    """A page that omits the attribute keeps working, with diagrams shown as source."""
    page, requests, _ = await _open(chromium, _document([f"**Kept**\n\n{_DIAGRAM}"], vendor_base=False))
    try:
        await page.locator(".noca-markdown strong").wait_for()
        await page.locator("pre.mermaid").wait_for()
        assert "Alpha-->Beta" in (await page.locator("pre.mermaid").inner_text())
        assert not [path for path in requests if "mermaid" in path]
    finally:
        await page.close()
