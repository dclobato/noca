#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Administrators reach complete collection forms through the actual list UI."""

import asyncio
import re
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from playwright.async_api import Browser
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ArenaRole
from tests.arena._admin_problem_app import OfflineValkeyRuntime
from tests.arena.collection_test_helpers import collection_app, logo_bytes
from tests.arena.conftest import (
    _google_oauth_disabled_by_default,  # noqa: F401
    _reset_auth_fallback_limiters,  # noqa: F401
    _sqlite_arena_number,  # noqa: F401
)
from tests.arena.test_arena_problem_detail_routes import _create_user, _login_token
from tests.browser.test_editorial_ui import chromium  # noqa: F401

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _serve(app: FastAPI) -> AsyncIterator[str]:
    """Serve production routes/assets locally so redirects use real HTTP navigation."""
    shared = Path(__file__).resolve().parents[2] / "shared/static"
    app.mount("/static/shared-css", StaticFiles(directory=shared / "css"))
    app.mount("/static/webfonts", StaticFiles(directory=shared / "webfonts"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await task


async def test_list_create_edit_logo_and_return_journey(chromium: Browser, session: AsyncSession) -> None:  # noqa: F811
    """Use list links and native form redirects instead of opening edit by URL."""
    app = collection_app(session)
    app.state.valkey_runtime = OfflineValkeyRuntime()
    admin = await _create_user(session, name="Admin", email="management-ui@example.org", role=ArenaRole.ARENA_ADMIN)
    async with _serve(app) as base_url:
        page = await chromium.new_page(viewport={"width": 1440, "height": 1000})
        await page.context.add_cookies(
            [{"name": "arena_access_token", "value": _login_token(app, admin), "url": base_url}]
        )
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(base_url + "/admin/collections", wait_until="networkidle")
        assert await page.locator("#taxonomy-new-modal, #taxonomy-edit-modal").count() == 0
        await page.get_by_role("link", name="Add new collection").click()
        await page.wait_for_url("**/admin/collections/new")
        await page.get_by_label("Name", exact=True).fill("Journey Event")
        await page.get_by_label("Slug", exact=True).fill("journey-event")
        await page.get_by_label("Reference website (optional)").fill("https://example.org/event")
        await page.locator(".CodeMirror").evaluate("el => el.CodeMirror.setValue('Event reference description')")
        await page.get_by_role("button", name="Save", exact=True).click()
        await page.wait_for_url(re.compile(r"/admin/collections(?:[?#].*)?$"))
        await page.get_by_role("link", name="Journey Event", exact=True).click()
        await page.wait_for_url("**/problems/c/journey-event")
        assert await page.get_by_role("heading", name="Journey Event", exact=False).count() == 1
        assert (
            await page.get_by_role("link", name="Open reference website").get_attribute("href")
            == "https://example.org/event"
        )
        await page.go_back()
        row = page.locator("tr[data-href]").filter(has=page.get_by_role("link", name="Journey Event", exact=True))
        await row.locator("td").nth(1).click()  # A non-interactive cell opens the read-only detail.
        await page.wait_for_url("**/problems/c/journey-event")
        await page.go_back()
        await row.get_by_role("link", name="Edit collection", exact=True).click()
        await page.wait_for_url(re.compile(r"/admin/collections/[^/]+/edit\?"))
        assert await page.get_by_label("Reference website (optional)").input_value() == "https://example.org/event"
        assert (
            await page.locator(".CodeMirror").evaluate("el => el.CodeMirror.getValue()")
            == "Event reference description"
        )
        await page.get_by_label("Name", exact=True).fill("Journey Event Updated")
        description = ("**Updated** [reference](https://example.org/guide) description. " * 12).strip()
        await page.locator(".CodeMirror").evaluate("(el, source) => el.CodeMirror.setValue(source)", description)
        await page.get_by_role("button", name="Manage logo").click()
        await page.locator("#logo-modal-file-input").set_input_files(
            {"name": "event.png", "mimeType": "image/png", "buffer": logo_bytes()}
        )
        await page.locator(".cropper-container").wait_for(state="visible")
        await page.locator("#logo-modal-save").click()
        await page.locator("#identity-logo-modal").wait_for(state="hidden")
        await page.get_by_role("button", name="Save", exact=True).click()
        await page.wait_for_url(re.compile(r"/admin/collections(?:[?#].*)?$"))
        row = page.locator("tr[data-href]").filter(
            has=page.get_by_role("link", name="Journey Event Updated", exact=True)
        )
        assert await row.get_by_role("link", name="https://example.org/event", exact=True).count() == 1
        await row.locator("img").wait_for()
        assert await row.locator("img").evaluate("el => el.complete && el.naturalWidth > 0")
        for width in (1440, 360):
            await page.set_viewport_size({"width": width, "height": 1000})
            if width == 360:
                await page.wait_for_function(
                    "() => document.getElementById('arena-sidebar').getBoundingClientRect().right <= 1"
                )
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            await page.screenshot(path=f"/tmp/noca-collection-management-{width}.png", full_page=True)
        await page.set_viewport_size({"width": 1440, "height": 1000})
        await row.get_by_role("link", name="Edit collection", exact=True).click()
        assert await page.get_by_label("Name", exact=True).input_value() == "Journey Event Updated"
        assert await page.locator(".CodeMirror").evaluate("el => el.CodeMirror.getValue()") == description
        assert await page.locator("[data-identity-logo-thumb]").get_attribute("src")
        await page.get_by_role("link", name="Back", exact=True).click()
        await page.wait_for_url(re.compile(r"/admin/collections(?:[?#].*)?$"))
        await row.get_by_role("button", name="Remove collection", exact=True).click()
        await page.locator("#taxonomy-delete-modal").wait_for(state="visible")
        await page.locator("#taxonomy-delete-modal").get_by_role("button", name="Cancel").click()
        await page.get_by_role("link", name="Collections", exact=True).click()
        await page.wait_for_url("**/collections")
        card = page.locator(".arena-ranking-choice-card").filter(has_text="Journey Event Updated")
        assert await card.locator("img").evaluate("el => el.complete && el.naturalWidth > 0")
        title = " ".join((await card.locator(".fw-semibold").inner_text()).split())
        assert title == "Journey Event Updated (0 problems)"
        preview = card.locator(".arena-collection-description-preview")
        await preview.locator("strong").first.wait_for()
        assert await preview.locator("strong").first.inner_text() == "Updated"
        reference = preview.get_by_role("link", name="reference", exact=True).first
        assert await reference.get_attribute("href") == "https://example.org/guide"
        assert "**" not in await preview.inner_text()
        assert await preview.evaluate("el => el.scrollHeight > el.clientHeight")
        assert await card.locator("a a").count() == 0
        assert await card.locator(".arena-ranking-choice-icon").count() == 0
        assert not errors
        await page.close()
