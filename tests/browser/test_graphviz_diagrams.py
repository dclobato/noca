#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Graphviz diagrams drawn by the shared Markdown pipeline (#374).

A minimal page loads the production scripts from the repository and renders
Markdown through ``noca-markdown.js``, which fetches ``noca-graphviz.js``, its
worker and Viz.js only for content holding a ```dot or ```graphviz block. The
worker can be replaced by a stub to make time limits deterministic, and every
response can carry the application's real, enforced Content-Security-Policy.
Interception is context-wide because a dedicated worker's own requests (its
script and ``importScripts``) are not page requests.
"""

import html
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Browser, BrowserContext, Page, Route

from shared.services.security_headers import _build_csp
from tests.browser.test_editorial_ui import chromium  # noqa: F401

pytestmark = pytest.mark.asyncio

_ORIGIN = "https://graphviz-harness.noca.invalid"
_STATIC = Path(__file__).resolve().parents[2] / "shared" / "static"
_ROOTS = {"/static/vendor/": _STATIC / "vendor", "/static/js/": _STATIC / "js"}
_MODULE = "/static/js/noca-graphviz.js"
_WORKER = "/static/js/noca-graphviz-worker.js"
_VIZ = "/static/vendor/viz-global.js"
_VENDOR = ("marked.min.js", "purify.min.js", "katex.min.js", "auto-render.min.js")
_PIPELINE = ("markdown-directives.js", "noca-math-shield.js")
_GRAPH = "```dot\ndigraph { Alpha -> Beta }\n```"
_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="40pt" height="20pt"><text>stub</text></svg>'
# Answers readiness, then either never answers a layout (hang) or answers after a delay.
_STUB_WORKER = """
self.onmessage = (event) => {
  if (event.data.type === 'init') { self.postMessage({type: 'ready'}); return; }
  if (DELAY_MS < 0) return;
  setTimeout(() => self.postMessage({
    type: 'result', id: event.data.id, status: 'success', svg: SVG, errors: []
  }), DELAY_MS);
};
"""


def _document(sources: list[str], *, preview: bool = False) -> str:
    """Return a page rendering each source through the real pipeline.

    Published containers bind declaratively; in preview mode the page instead
    calls ``NocaMarkdown.enhance(..., {preview: true})`` like the editor does.
    """
    scripts = [f'<script src="/static/vendor/{name}" defer></script>' for name in _VENDOR]
    scripts += [f'<script src="/static/js/{name}" defer></script>' for name in _PIPELINE]
    scripts.append(
        '<script src="/static/js/noca-markdown.js?v=test" data-noca-vendor-base="/static/vendor/" defer></script>'
    )
    if preview:
        blocks = [
            f'<div class="editor-preview" id="preview-{index}"></div>'
            # Script content is not entity-decoded; only a closing tag must be kept out of it.
            f'<script id="src-{index}" type="application/json">{json.dumps(source).replace("</", "<\\/")}</script>'
            for index, source in enumerate(sources)
        ]
    else:
        blocks = [
            f'<div class="noca-markdown" data-noca-markdown="src-{index}"></div>'
            f'<script id="src-{index}" type="text/plain">{html.escape(source)}</script>'
            for index, source in enumerate(sources)
        ]
    head = "<!DOCTYPE html><html><head><meta charset='utf-8'>" + "".join(scripts) + "</head>"
    return head + "<body>" + "".join(blocks) + "</body></html>"


async def _open(
    browser: Browser,
    document: str,
    *,
    csp: str | None = None,
    stub_delay_ms: int | None = None,
) -> tuple[BrowserContext, Page, list[str]]:
    """Serve the page and repository assets; record every requested URL."""
    context = await browser.new_context()
    requests: list[str] = []
    headers = {"Content-Security-Policy": csp} if csp else {}

    async def serve(route: Route) -> None:
        url = route.request.url
        path = urlsplit(url).path
        requests.append(url)
        if path == "/":
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=document, headers=headers)
            return
        if path == _WORKER and stub_delay_ms is not None:
            stub = _STUB_WORKER.replace("DELAY_MS", str(stub_delay_ms)).replace("SVG", json.dumps(_SVG))
            await route.fulfill(status=200, content_type="text/javascript", body=stub, headers=headers)
            return
        for prefix, root in _ROOTS.items():
            asset = root / path.removeprefix(prefix)
            if path.startswith(prefix) and asset.is_file():
                await route.fulfill(
                    status=200, content_type="text/javascript", body=asset.read_bytes(), headers=headers
                )
                return
        await route.abort()

    await context.add_init_script(
        "window.__violations = [];"
        "document.addEventListener('securitypolicyviolation', e => window.__violations.push(e.effectiveDirective));"
    )
    await context.route("**/*", serve)
    page = await context.new_page()
    await page.goto(_ORIGIN + "/", wait_until="domcontentloaded")
    return context, page, requests


async def _preview(page: Page, count: int) -> None:
    """Render preview containers the way the statement editor does."""
    await page.wait_for_function("window.NocaMarkdown && window.marked")
    await page.evaluate(
        """async (count) => {
          for (let i = 0; i < count; i++) {
            const el = document.getElementById('preview-' + i);
            el.innerHTML = NocaMarkdown.toHtml(JSON.parse(document.getElementById('src-' + i).textContent));
            await NocaMarkdown.enhance(el, {preview: true});
          }
          window.__previewDone = true;
        }""",
        count,
    )


def _paths(requests: list[str], path: str) -> list[str]:
    """Return the requested URLs whose path is ``path``."""
    return [url for url in requests if urlsplit(url).path == path]


async def test_markdown_without_dot_never_loads_graphviz(chromium: Browser) -> None:  # noqa: F811
    """Pages without diagrams fetch neither the module, the worker nor Viz.js."""
    context, page, requests = await _open(chromium, _document(["**Bold** and $x^2$.", "```text\nplain\n```"]))
    try:
        await page.locator(".noca-markdown .katex").first.wait_for()
        await page.wait_for_load_state("networkidle")
        assert not [url for url in requests if urlsplit(url).path in {_MODULE, _WORKER, _VIZ}]
    finally:
        await context.close()


async def test_dot_blocks_render_with_one_download_each(chromium: Browser) -> None:  # noqa: F811
    """Three diagrams in two containers share one module, one worker and one Viz.js download."""
    sources = [f"Intro\n\n{_GRAPH}", "```graphviz\ngraph { x -- y }\n```\n\nBetween\n\n" + _GRAPH]
    context, page, requests = await _open(chromium, _document(sources))
    try:
        await page.wait_for_function("document.querySelectorAll('figure.noca-graphviz svg').length === 3")
        assert await page.locator("pre code.language-dot").count() == 0
        for path in (_MODULE, _WORKER, _VIZ):
            urls = _paths(requests, path)
            assert len(urls) == 1, path
            assert urls[0].endswith("?v=test"), "every on-demand file carries the release query"
        assert "Alpha" in await page.locator("figure.noca-graphviz").first.inner_text()
    finally:
        await context.close()


async def test_links_are_kept_but_scripts_are_not(chromium: Browser) -> None:  # noqa: F811
    """By decision DOT links stay (opening a new tab); DOMPurify still removes script-bearing ones."""
    source = (
        "```dot\ndigraph {\n"
        '  ok [URL="https://example.com/ok"];\n'
        '  bad [URL="javascript:window.__pwned=1"];\n'
        "  ok -> bad;\n}\n```"
    )
    context, page, _ = await _open(chromium, _document([source]))
    try:
        await page.locator("figure.noca-graphviz svg").wait_for()
        targets = await page.locator("figure.noca-graphviz a").evaluate_all(
            "links => links.map(a => [a.getAttribute('href') || a.getAttribute('xlink:href') || '',"
            " a.getAttribute('target'), a.getAttribute('rel')])"
        )
        assert ["https://example.com/ok", "_blank", "noopener noreferrer"] in targets
        assert not [target for target in targets if target[0].lower().startswith("javascript:")]
        await page.locator("figure.noca-graphviz a").first.click(modifiers=["Alt"], no_wait_after=True)
        assert await page.evaluate("window.__pwned") is None
    finally:
        await context.close()


async def test_invalid_dot_keeps_source_with_a_note_when_published(chromium: Browser) -> None:  # noqa: F811
    """A published page shows the source and a short note; math and directives still render."""
    source = "::: align center\n\nCentered words.\n\n$x^2$\n\n```dot\ndigraph { Alpha -> \n```\n\n" + _GRAPH
    context, page, _ = await _open(chromium, _document([source]))
    try:
        await page.locator("figure.noca-graphviz svg").wait_for()
        note = page.locator(".noca-graphviz-note")
        assert await note.inner_text() == "Diagram could not be drawn."
        assert "digraph { Alpha ->" in await page.locator("pre code.language-dot").inner_text()
        assert await page.locator(".noca-graphviz-error").count() == 0
        assert await page.locator(".noca-markdown .katex").count() == 1
        assert await page.locator("p.noca-markdown-align-center").count() == 1
    finally:
        await context.close()


async def test_invalid_dot_shows_graphviz_message_in_the_preview(chromium: Browser) -> None:  # noqa: F811
    """The editor preview tells the author what Graphviz rejected."""
    context, page, _ = await _open(chromium, _document(["```dot\ndigraph { Alpha -> \n```"], preview=True))
    try:
        await _preview(page, 1)
        error = page.locator(".editor-preview .noca-graphviz-error")
        await error.wait_for()
        assert "syntax error" in (await error.inner_text()).lower()
        assert await page.locator(".editor-preview .noca-graphviz-note").count() == 0
        assert await page.locator(".editor-preview pre code.language-dot").count() == 1
    finally:
        await context.close()


async def test_slow_layouts_time_out_and_stop_the_page(chromium: Browser) -> None:  # noqa: F811
    """Two 5 s timeouts end Graphviz work on a published page; the rest fall back at once."""
    context, page, requests = await _open(chromium, _document([f"{_GRAPH}\n\n{_GRAPH}\n\n{_GRAPH}"]), stub_delay_ms=-1)
    try:
        await page.wait_for_function("document.querySelectorAll('.noca-graphviz-note').length === 3", timeout=20_000)
        assert await page.locator("figure.noca-graphviz").count() == 0
        # The first timeout recreates the worker for the second diagram; the breaker spares a third.
        assert len(_paths(requests, _WORKER)) == 2
    finally:
        await context.close()


async def test_enforced_csp_allows_the_worker_and_webassembly(chromium: Browser) -> None:  # noqa: F811
    """With the application's real policy enforced on page and worker, diagrams render without violations."""
    context, page, _ = await _open(chromium, _document([_GRAPH]), csp=_build_csp())
    try:
        await page.locator("figure.noca-graphviz svg").wait_for()
        assert await page.evaluate("window.__violations") == []
    finally:
        await context.close()


async def test_csp_without_wasm_unsafe_eval_blocks_graphviz(chromium: Browser) -> None:  # noqa: F811
    """Without 'wasm-unsafe-eval' the worker cannot compile Viz.js, so the diagram falls back."""
    legacy = _build_csp().replace(" 'wasm-unsafe-eval'", "")
    assert "wasm-unsafe-eval" not in legacy
    context, page, _ = await _open(chromium, _document([_GRAPH]), csp=legacy)
    try:
        await page.locator(".noca-graphviz-note").wait_for(timeout=15_000)
        assert await page.locator("figure.noca-graphviz").count() == 0
    finally:
        await context.close()


async def test_dark_theme_inverts_the_drawing_on_screen_only(chromium: Browser) -> None:  # noqa: F811
    """In the dark theme the drawing is inverted and Graphviz's white page cleared; light and print stay as drawn."""
    probe = """() => {
      const svg = document.querySelector('figure.noca-graphviz svg');
      return [getComputedStyle(svg).filter, getComputedStyle(svg.querySelector('g.graph > polygon')).fill];
    }"""
    context, page, _ = await _open(chromium, _document([_GRAPH]))
    try:
        await page.locator("figure.noca-graphviz svg").wait_for()
        # A <style> element, not add_style_tag: common.css @imports sheets the harness does not serve.
        await page.evaluate(
            "css => document.head.appendChild(Object.assign(document.createElement('style'), {textContent: css}))",
            (_STATIC / "css" / "common.css").read_text(encoding="utf-8"),
        )
        assert await page.evaluate(probe) == ["none", "rgb(255, 255, 255)"]
        await page.evaluate("document.documentElement.setAttribute('data-bs-theme', 'dark')")
        assert await page.evaluate(probe) == ["invert(1) hue-rotate(180deg)", "rgba(0, 0, 0, 0)"]
        await page.emulate_media(media="print")
        assert await page.evaluate(probe) == ["none", "rgb(255, 255, 255)"]
    finally:
        await context.close()
