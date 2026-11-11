#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Fallback submission and rejected single-case edits remain usable and protected."""

import re

import pytest
from playwright.async_api import Browser, Dialog, expect
from sqlalchemy.ext.asyncio import AsyncSession

from tests.arena.conftest import (  # noqa: F401
    _google_oauth_disabled_by_default,
    _reset_auth_fallback_limiters,
    _sqlite_arena_number,
)
from tests.arena.test_admin_problem_judgment import _cases as arena_cases
from tests.browser.test_editorial_ui import _load_document, chromium  # noqa: F401
from tests.browser.test_explanation_editor_ui import _client, _value
from tests.web.test_contest_admin_problem_chooser import upcoming_contest  # noqa: F401
from tests.web.test_contest_admin_problem_judgment import _cases as web_cases
from web.models.contest import Contest
from web.models.users import UberAdmin

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("module", ["web", "arena"])
async def test_missing_preview_library_still_allows_native_form_save(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,  # noqa: F811
    module: str,
) -> None:
    """Without KaTeX no preview is attempted, and native text still reaches validation and storage."""
    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, module)
    page = await chromium.new_page()
    try:
        await page.add_init_script("Object.defineProperty(window, 'katex', {get:()=>undefined, set:()=>{}})")
        await _load_document(page, client, path, await client.get(path), module)
        await page.locator("#tc-add-row-btn").click()
        await page.locator("#tc_in_0").fill("input")
        await page.locator("#tc_out_0").fill("output")
        await page.locator("#tc_explanation_0").fill("**Fallback** $x^2$")
        await expect(page.locator("#tc_explanation_0")).to_be_visible()
        assert await page.locator(".EasyMDEContainer").count() == 0
        await page.get_by_role("button", name="Save new test cases").click()
        await page.wait_for_load_state("networkidle")
        cases = await (arena_cases if module == "arena" else web_cases)(session, problem_id)
        assert cases[-1].explanation == "**Fallback** $x^2$"
    finally:
        await page.close()
        await client.aclose()


@pytest.mark.parametrize("module", ["web", "arena"])
async def test_unavailable_mermaid_keeps_the_editor_and_shows_diagram_source(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,  # noqa: F811
    module: str,
) -> None:
    """Mermaid loads on demand, so its absence costs only the diagram, never the editor or the save."""
    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, module)
    page = await chromium.new_page()
    source = "**Fallback** $x^2$\n\n```mermaid\ngraph TD; Alpha-->Beta\n```"
    try:
        # The fetched script runs, but its global never sticks: the loader must treat that as a failure.
        await page.add_init_script("Object.defineProperty(window, 'mermaid', {get:()=>undefined, set:()=>{}})")
        await _load_document(page, client, path, await client.get(path), module)
        await page.locator("#tc-add-row-btn").click()
        await page.locator("#tc_in_0").fill("input")
        await page.locator("#tc_out_0").fill("output")
        row = page.locator(".noca-inline-entry").first
        await expect(row.locator(".EasyMDEContainer")).to_have_count(1)
        await _value(page, 0, source)
        await row.get_by_title(re.compile("Toggle Preview")).click()
        preview = row.locator(".editor-preview")
        await preview.locator(".katex").first.wait_for()
        await expect(preview.locator("pre.mermaid")).to_contain_text("Alpha-->Beta")
        assert await preview.locator(".mermaid svg").count() == 0
        await page.get_by_role("button", name="Save new test cases").click()
        await page.wait_for_load_state("networkidle")
        cases = await (arena_cases if module == "arena" else web_cases)(session, problem_id)
        assert cases[-1].explanation.replace("\r\n", "\n") == source
    finally:
        await page.close()
        await client.aclose()


@pytest.mark.parametrize("module", ["web", "arena"])
async def test_rejected_individual_edit_warns_before_discarding_source(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,  # noqa: F811
    module: str,
) -> None:
    """A fresh 422 document starts dirty even when its author has not typed again."""
    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, module)
    page = await chromium.new_page()
    try:
        tc = (await (arena_cases if module == "arena" else web_cases)(session, problem_id))[0]
        if module == "arena":
            path = f"/admin/problems/{problem_id}/testcases/{tc.id}/edit"
            data = {"input_content": "in", "output_content": "out"}
        else:
            path = path.split("/judgment")[0] + f"/test-cases/{tc.id}/edit"
            data = {"tc_in": "in", "tc_out": "out"}
        response = await client.post(path, data=data | {"explanation": "https://invalid.example"})
        assert response.status_code == 422
        await _load_document(page, client, path, response, module)
        warnings = []

        async def cancel(dialog: Dialog) -> None:
            warnings.append(dialog.message)
            await dialog.dismiss()

        page.on("dialog", cancel)
        await page.get_by_role("link", name="Cancel", exact=True).click()
        assert warnings and "unsaved" in warnings[-1]
        assert page.url.endswith(path)
        assert await page.input_value("#tc_explanation") == "https://invalid.example"
    finally:
        await page.close()
        await client.aclose()
