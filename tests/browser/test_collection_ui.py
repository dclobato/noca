#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real collection editor, independent logo crop flow, and responsive public header."""

import re

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.async_api import Browser
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection
from shared.enumerations import ArenaRole
from tests.arena._admin_problem_app import OfflineValkeyRuntime
from tests.arena.collection_test_helpers import collection_app, logo_bytes
from tests.arena.conftest import (
    _google_oauth_disabled_by_default,  # noqa: F401
    _reset_auth_fallback_limiters,  # noqa: F401
    _sqlite_arena_number,  # noqa: F401
)
from tests.arena.test_arena_problem_detail_routes import _create_user, _login_token
from tests.browser.test_editorial_ui import _IMAGE, _load_document, chromium  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_collection_editor_logo_and_header_under_enforced_csp(chromium: Browser, session: AsyncSession) -> None:  # noqa: F811
    """Shared preview/crop work without losing unsaved text, on desktop and mobile."""
    app = collection_app(session)
    app.state.valkey_runtime = OfflineValkeyRuntime()
    admin = await _create_user(
        session, name="Admin", email="collection-browser@example.org", role=ArenaRole.ARENA_ADMIN
    )
    collection = ArenaCollection(
        name="Programming Event", slug="event", description="Existing description", url="https://example.org"
    )
    session.add(collection)
    await session.commit()
    path = f"/admin/collections/{collection.id}/edit"
    markdown = f"[Event guide](https://example.org/guide)\n\n![Event diagram]({_IMAGE})\n\n$x^2$"
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, admin)},
    ) as client:
        page = await chromium.new_page(viewport={"width": 1440, "height": 1000})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        response = await client.get(path)
        assert response.status_code == 200
        images = await _load_document(page, client, path, response, "arena")
        cm = page.locator(".CodeMirror")
        await cm.wait_for(state="attached")
        for value, valid in [
            ("   ", False),
            ("x" * 25_000, False),
            ("😀" * 20_000, True),
            ("😀" * 20_001, False),
            ("x\n" * 10_000, True),
        ]:
            await cm.evaluate("(el, text) => el.CodeMirror.setValue(text)", value)
            accepted = await page.locator("#collection-form").evaluate(
                "form => form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}))"
            )
            assert accepted is valid
            assert await page.locator("#collection-description-client-error").is_visible() is not valid
        await cm.evaluate("(el, text) => el.CodeMirror.setValue(text)", markdown)
        await page.get_by_title(re.compile("Toggle Preview")).click()
        preview = page.locator(".editor-preview-active")
        await preview.locator(".katex").wait_for()
        await preview.locator("img").wait_for()
        await preview.locator("img").scroll_into_view_if_needed()
        await page.wait_for_function("document.querySelector('.editor-preview img').naturalWidth === 1600")
        assert images and all("referer" not in headers for headers in images)
        for width in (1440, 360):
            await page.set_viewport_size({"width": width, "height": 1000})
            await page.wait_for_timeout(350)
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            await page.screenshot(path=f"/tmp/noca-collection-form-{width}.png", full_page=True)
        await page.set_viewport_size({"width": 1440, "height": 1000})
        await page.get_by_role("button", name="Manage logo").click()
        await page.locator("#logo-modal-file-input").set_input_files(
            {"name": "event.png", "mimeType": "image/png", "buffer": logo_bytes()}
        )
        await page.locator(".cropper-container").wait_for(state="visible")
        await page.locator("#logo-modal-save").click()
        await page.locator("#identity-logo-modal").wait_for(state="hidden")
        assert await page.input_value("#collection-description-editor") == markdown
        assert await page.locator("[data-identity-logo-thumb]").get_attribute("src")
        await page.close()
        saved = await client.post(
            path,
            data={"name": collection.name, "slug": collection.slug, "url": collection.url, "description": markdown},
        )
        assert saved.status_code == 303
        public = await client.get("/problems/c/event")
        public_page = await chromium.new_page(viewport={"width": 1440, "height": 1000})
        public_page.on("pageerror", lambda error: errors.append(str(error)))
        await _load_document(public_page, client, "/problems/c/event", public, "arena")
        await public_page.locator(".noca-markdown .katex").wait_for()
        assert (
            await public_page.get_by_role("link", name="Open reference website").get_attribute("href")
            == "https://example.org"
        )
        assert await public_page.get_by_role("link", name="Programming Event", exact=True).count() == 0
        assert await public_page.get_by_role("link", name="All problems", exact=True).count() == 0
        assert await public_page.locator(".arena-ranking-header img").get_attribute("src")
        for width in (1440, 360):
            await public_page.set_viewport_size({"width": width, "height": 1000})
            await public_page.wait_for_timeout(350)
            assert await public_page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            await public_page.screenshot(path=f"/tmp/noca-collection-public-{width}.png", full_page=True)
        assert not errors
        await public_page.close()


@pytest.mark.parametrize("rich_editor", [True, False])
async def test_description_validation_matches_server_and_clears_422_feedback(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    rich_editor: bool,
) -> None:
    """Whitespace, emoji limits and stale error feedback agree in editor and fallback."""
    app = collection_app(session)
    app.state.valkey_runtime = OfflineValkeyRuntime()
    admin = await _create_user(session, name="Admin", email="parity@example.org", role=ArenaRole.ARENA_ADMIN)
    collection = ArenaCollection(name="Event", slug="event", description="Saved")
    session.add(collection)
    await session.commit()
    path = f"/admin/collections/{collection.id}/edit"
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, admin)},
    ) as client:
        rejected = await client.post(path, data={"name": "Event", "slug": "event", "description": ""})
        assert rejected.status_code == 422
        page = await chromium.new_page()
        if not rich_editor:
            await page.add_init_script(
                "document.addEventListener('DOMContentLoaded', () => { window.NocaStatementEditor = undefined; });"
            )
        await _load_document(page, client, path, rejected, "arena")
        textarea = page.locator("#collection-description-editor")
        assert await page.locator("#collection-description-error").is_visible()
        assert await textarea.get_attribute("maxlength") is None
        whitespace = "".join(chr(codepoint) for codepoint in range(0x110000) if chr(codepoint).isspace())
        for source in [
            "Corrected description",
            whitespace,
            "\ufeff",
            "\x1c" + "x" * 20_000 + "\x85",
            "\ufeff" + "x" * 20_000,
            "x" + " " * 20_000 + "x",
            " " * 20_000 + "x" + " " * 20_000,
            "😀" * 15_000,
            "😀" * 20_000,
            "😀" * 20_001,
        ]:
            normalized = source.replace("\r\n", "\n").replace("\r", "\n").strip()
            expected = bool(normalized) and len(normalized) <= 20_000
            if rich_editor:
                await page.locator(".CodeMirror").evaluate("(el, value) => el.CodeMirror.setValue(value)", source)
                input_field = page.locator(".CodeMirror textarea")
            else:
                assert await page.locator(".CodeMirror").count() == 0
                await textarea.fill(source)
                assert (await textarea.input_value()).replace("\r\n", "\n").replace("\r", "\n") == source.replace(
                    "\r\n", "\n"
                ).replace("\r", "\n")
                input_field = textarea
            if source == "Corrected description":
                assert await page.locator("#collection-description-error").count() == 0
                assert await input_field.get_attribute("aria-invalid") == "false"
            accepted = await page.locator("#collection-form").evaluate(
                "form => form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}))"
            )
            assert accepted is expected
            assert await page.locator("#collection-description-error").count() == 0
            assert (
                "collection-description-error"
                not in (await input_field.get_attribute("aria-describedby") or "").split()
            )
            assert await input_field.get_attribute("aria-invalid") == ("false" if expected else "true")
            saved = await client.post(path, data={"name": "Event", "slug": "event", "description": source})
            assert saved.status_code == (303 if expected else 422)
        await page.close()


@pytest.mark.parametrize("rich_editor", [True, False])
async def test_server_markdown_error_survives_local_length_validation(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    rich_editor: bool,
) -> None:
    """Local validity cannot dismiss a server-only Markdown validation error."""
    app = collection_app(session)
    app.state.valkey_runtime = OfflineValkeyRuntime()
    admin = await _create_user(session, name="Admin", email="html-error@example.org", role=ArenaRole.ARENA_ADMIN)
    collection = ArenaCollection(name="Event", slug="event", description="Saved")
    session.add(collection)
    await session.commit()
    path = f"/admin/collections/{collection.id}/edit"
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, admin)},
    ) as client:
        rejected = await client.post(path, data={"name": "Event", "slug": "event", "description": "<div>bad</div>"})
        assert rejected.status_code == 422
        page = await chromium.new_page()
        if not rich_editor:
            await page.add_init_script(
                "document.addEventListener('DOMContentLoaded', () => { window.NocaStatementEditor = undefined; });"
            )
        await _load_document(page, client, path, rejected, "arena")
        error = page.locator("#collection-description-error")
        assert "html" in (await error.inner_text()).lower()
        assert await error.get_attribute("data-client-revalidatable") == "false"
        for value in ["<div>bad</div>x", "Corrected Markdown"]:
            if rich_editor:
                await page.locator(".CodeMirror").evaluate("(el, value) => el.CodeMirror.setValue(value)", value)
                input_field = page.locator(".CodeMirror textarea")
            else:
                input_field = page.locator("#collection-description-editor")
                await input_field.fill(value)
            assert await error.is_visible()
            assert await input_field.get_attribute("aria-invalid") == "true"
            assert "collection-description-error" in (await input_field.get_attribute("aria-describedby") or "").split()
        # Keep the warning until the server has actually accepted the corrected source.
        assert await page.locator("#collection-form").evaluate(
            "form => form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}))"
        )
        saved = await client.post(path, data={"name": "Event", "slug": "event", "description": "Corrected Markdown"})
        assert saved.status_code == 303
        fresh = await client.get(path)
        assert 'id="collection-description-error"' not in fresh.text
        await page.close()
