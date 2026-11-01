#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Headless Chromium that turns a print page into A4 PDF bytes.

One browser process is kept for the worker's lifetime; each job gets a fresh,
isolated context that is closed afterwards. Network isolation is layered:

1. every request is intercepted and either fulfilled from the asset allowlist
   (:func:`renderer.page.resolve_asset`) or aborted;
2. the browser is pointed at an unreachable proxy with the implicit loopback
   bypass removed, so anything that escapes interception cannot connect;
3. host resolution is disabled outright.
"""

from __future__ import annotations

import asyncio
import io
import logging

from playwright.async_api import Browser, Playwright, Route, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pypdf import PdfReader

from renderer.page import PAGE_PATH, RENDER_ORIGIN, resolve_asset

logger = logging.getLogger(__name__)

_CHROMIUM_ARGS = [
    "--host-resolver-rules=MAP * ~NOTFOUND",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--no-first-run",
]
_DEAD_PROXY = {"server": "http://127.0.0.1:9", "bypass": "<-loopback>"}


class RenderError(RuntimeError):
    """Raised when a page cannot be rendered to an acceptable PDF."""


class PdfPrinter:
    """Long-lived headless Chromium used to print one page per call."""

    def __init__(self, *, sandbox: bool, timeout_seconds: float, max_pages: int) -> None:
        """Configure the printer; call :meth:`start` before :meth:`print_page`.

        Args:
            sandbox: Whether Chromium runs with its sandbox.
            timeout_seconds: Budget for loading, rendering, and printing one page.
            max_pages: Page ceiling; longer output is rejected.
        """
        self._sandbox = sandbox
        self._timeout_seconds = timeout_seconds
        self._max_pages = max_pages
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None

    async def start(self) -> None:
        """Launch Playwright and Chromium."""
        self._playwright = await async_playwright().start()
        await self._launch()

    async def _launch(self) -> None:
        assert self._playwright is not None
        self._browser = await self._playwright.chromium.launch(
            headless=True,
            chromium_sandbox=self._sandbox,
            args=_CHROMIUM_ARGS,
            proxy=_DEAD_PROXY,  # type: ignore[arg-type]
        )
        logger.info("Chromium %s launched (sandbox=%s)", self._browser.version, self._sandbox)

    async def stop(self) -> None:
        """Close Chromium and Playwright."""
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None

    async def print_page(self, html: str, *, enforce_page_limit: bool = True) -> bytes:
        """Load ``html`` in an isolated context and print it to A4.

        Args:
            html: The complete print page.
            enforce_page_limit: Disable only for the complete administrative history report.

        Returns:
            The PDF bytes.

        Raises:
            RenderError: When the page fails to render, times out, or exceeds
                the page ceiling.
        """
        if self._browser is None or not self._browser.is_connected():
            logger.warning("Chromium is not connected; relaunching")
            await self._launch()
        assert self._browser is not None

        context = await self._browser.new_context(service_workers="block", accept_downloads=False)
        try:
            page = await context.new_page()

            async def handle(route: Route) -> None:
                url = route.request.url
                if url == RENDER_ORIGIN + PAGE_PATH:
                    await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
                    return
                asset = resolve_asset(url)
                if asset is None:
                    logger.debug("Blocked request from print page: %s", url)
                    await route.abort("blockedbyclient")
                    return
                path, content_type = asset
                await route.fulfill(status=200, content_type=content_type, body=path.read_bytes())

            await context.route("**/*", handle)
            page.on("console", lambda message: logger.debug("print page console: %s", message.text))

            timeout_ms = self._timeout_seconds * 1000
            try:
                async with asyncio.timeout(self._timeout_seconds):
                    await page.goto(RENDER_ORIGIN + PAGE_PATH, wait_until="load", timeout=timeout_ms)
                    await page.wait_for_function(
                        "document.documentElement.hasAttribute('data-noca-render')", timeout=timeout_ms
                    )
                    state = await page.get_attribute("html", "data-noca-render")
                    if state != "done":
                        reason = await page.get_attribute("html", "data-noca-render-error")
                        raise RenderError(f"Page rendering failed: {reason or 'unknown error'}")
                    pdf = await page.pdf(format="A4", print_background=True, prefer_css_page_size=True)
            except (TimeoutError, PlaywrightTimeoutError) as exc:
                raise RenderError(f"Rendering exceeded {self._timeout_seconds:g}s") from exc
            except PlaywrightError as exc:
                raise RenderError(f"Chromium failed to render the page: {exc.message}") from exc
        finally:
            await context.close()

        pages = len(PdfReader(io.BytesIO(pdf)).pages)
        if enforce_page_limit and pages > self._max_pages:
            raise RenderError(f"Rendered {pages} pages; the limit is {self._max_pages}")
        return pdf
