#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real Web/Arena explanation editors, with ASGI persistence and local Chromium."""

from __future__ import annotations

import re

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.async_api import Browser, Dialog, Page, expect
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.services.security_headers import SecurityHeaderSettings, SecurityHeadersMiddleware
from tests.arena._admin_problem_app import OfflineValkeyRuntime, build_admin_app, create_user, login_token
from tests.arena.conftest import (  # noqa: F401
    _google_oauth_disabled_by_default,
    _reset_auth_fallback_limiters,
    _sqlite_arena_number,
)
from tests.arena.test_admin_problem_judgment import _cases as arena_cases
from tests.arena.test_admin_problem_judgment import _make_problem as arena_problem
from tests.browser.test_editorial_ui import _load_document, chromium  # noqa: F401
from tests.web.test_contest_admin_problem_chooser import _build_app, upcoming_contest  # noqa: F401
from tests.web.test_contest_admin_problem_judgment import _cases as web_cases
from tests.web.test_contest_admin_problem_judgment import _make_problem as web_problem
from web.models.contest import Contest
from web.models.users import UberAdmin
from web.routes.contest_admin_problem_tc import router as tc_router
from web.routes.contest_admin_problem_tc_pages import router as tc_pages_router

pytestmark = pytest.mark.asyncio
_ORIGIN = "http://testserver"
_MARKDOWN = """**Why** $x^2$.

::: align center

Centered paragraph.

::: table-border on

| a | b |
| - | - |
| 1 | 2 |

```mermaid
graph TD; A-->B
```
"""


async def _client(
    session: AsyncSession, contest: Contest, actor: UberAdmin, module: str, *, interactive: bool = False
) -> tuple[AsyncClient, str, str]:
    """Create real, editable judgment data, avoiding live-server credentials."""
    strategy = ProblemValidatorType.INTERACTIVE if interactive else ProblemValidatorType.STANDARD
    cookies = {}
    if module == "arena":
        app = build_admin_app(session)
        judge = await create_user(
            session, email="explanation-browser@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
        )
        cookies = {"arena_access_token": login_token(app, judge)}
        problem_id = await arena_problem(session, judge.id, validator_type=strategy)
        path = f"/admin/problems/{problem_id}/judgment/test-cases"
    else:
        app = _build_app(session, contest, actor)
        app.include_router(tc_router)
        app.include_router(tc_pages_router)
        problem = await web_problem(session, contest, validator_type=strategy)
        problem_id = problem.id
        path = f"/c/{contest.login_slug}/admin/problems/{problem_id}/judgment/test-cases"
    app.state.valkey_runtime = OfflineValkeyRuntime()
    app.add_middleware(
        SecurityHeadersMiddleware,
        settings=SecurityHeaderSettings(enabled=True, csp_report_only=False, hsts_enabled=False),
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN, cookies=cookies), path, problem_id


async def _value(page: Page, index: int, source: str) -> None:
    """Change a specific editor through CodeMirror's editing API."""
    await page.locator(f"#tc_explanation_{index}").evaluate(
        "(el, text) => NocaTestcaseExplanations.get(el).mde.codemirror.setValue(text)", source
    )


@pytest.mark.parametrize("module", ["web", "arena"])
async def test_many_independent_explanations_preview_save_and_lifecycle(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    module: str,  # noqa: F811
) -> None:
    """Twenty drafts persist independently; hundred remove cycles release their instances."""
    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, module)
    page = await chromium.new_page(viewport={"width": 1440, "height": 1000})
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    # Mermaid is fetched on demand by the shared pipeline, never listed by the page.
    mermaid_requests: list[str] = []
    page.on("request", lambda request: mermaid_requests.append(request.url) if "mermaid" in request.url else None)
    try:
        await page.add_init_script(
            """(() => {
          const add = EventTarget.prototype.addEventListener;
          const remove = EventTarget.prototype.removeEventListener;
          const active = [];
          function watched(target, type) {
            return (target === document && type === 'keydown')
              || (target instanceof HTMLFormElement && type === 'submit');
          }
          EventTarget.prototype.addEventListener = function(type, listener, options) {
            if (watched(this, type) && !active.some(x =>
              x.target === this && x.type === type && x.listener === listener))
              active.push({target:this, type, listener});
            return add.call(this, type, listener, options);
          };
          EventTarget.prototype.removeEventListener = function(type, listener, options) {
            const index = active.findIndex(x => x.target === this && x.type === type && x.listener === listener);
            if (index >= 0) active.splice(index, 1);
            return remove.call(this, type, listener, options);
          };
          window.explanationListenerCount = () => active.length;
        })();"""
        )
        await _load_document(page, client, path, await client.get(path), module)
        for i in range(20):
            await page.locator("#tc-add-row-btn").click()
            await page.locator(f"#tc_in_{i}").fill(f"input-{i}\n")
            await page.locator(f"#tc_out_{i}").fill(f"output-{i}\n")
            await _value(page, i, f"**Explanation {i}**")
        assert await page.evaluate("NocaTestcaseExplanations.size") == 20
        assert (
            await page.evaluate("""async () => {
          const original = Map.prototype.forEach;
          const field = document.querySelector('#tc_explanation_0');
          let scans = 0;
          Map.prototype.forEach = function (...args) {
            if (this.has(field)) scans++;
            return original.apply(this, args);
          };
          try {
            NocaTestcaseExplanations.get(field).mde.codemirror.replaceRange('x', {line:0, ch:0});
            await new Promise(resolve => setTimeout(resolve, 100));
            return scans;
          } finally { Map.prototype.forEach = original; }
        }""")
            == 0
        )
        assert await page.locator(".editor-preview-active").count() == 0
        row = page.locator(".noca-inline-entry").first
        assert await row.get_by_title(re.compile("Create Link|Insert Image")).count() == 0
        modal = page.locator("#syntaxModal")
        # Visibility starts before Bootstrap finishes opening. Closing during
        # that transition is ignored, leaving the dialog over the toolbar.
        await modal.evaluate("""el => {
          el.addEventListener('shown.bs.modal', () => {
            el.dataset.testShown = 'true';
          }, {once: true});
        }""")
        await row.get_by_role("button", name="Syntax examples").click()
        await expect(modal).to_have_attribute("data-test-shown", "true")
        await modal.get_by_role("button", name="Close").first.click()
        await expect(modal).to_be_hidden()
        await expect(page.locator(".modal-backdrop")).to_have_count(0)
        # Actual toolbar actions, including shared table/alignment buttons.
        for title in [
            "Bold",
            "Italic",
            "Heading",
            "Quote",
            "Generic List",
            "Numbered List",
            "Code",
            "Insert Horizontal Line",
            "Insert table",
            "Align paragraph left",
            "Align paragraph center",
            "Align paragraph right",
        ]:
            await _value(page, 0, "text")
            await row.get_by_title(re.compile("^" + title)).click()
            assert await page.input_value("#tc_explanation_0") != "text"
        external = []
        page.on(
            "request", lambda request: external.append(request.url) if not request.url.startswith(_ORIGIN) else None
        )
        await _value(page, 0, "[bad](https://invalid.example) ![bad](https://invalid.example/image.png)")
        await row.get_by_title(re.compile("Toggle Preview")).click()
        await expect(row.locator(".editor-preview-active")).to_have_count(1)
        assert await row.locator(".editor-preview a, .editor-preview img").count() == 0
        await row.get_by_title(re.compile("Toggle Preview")).click()
        assert external == []
        assert mermaid_requests == [], "Mermaid was fetched before any preview held a diagram"
        await _value(page, 0, _MARKDOWN)
        await _value(page, 10, "middle changed")
        await page.locator("#tc_explanation_10").evaluate(
            "el => NocaTestcaseExplanations.get(el).mde.codemirror.undo()"
        )
        assert await page.input_value("#tc_explanation_10") == "**Explanation 10**"
        await row.get_by_title(re.compile("Toggle Preview")).click()
        preview = row.locator(".editor-preview")
        await preview.locator(".katex").first.wait_for()
        await preview.locator(".mermaid svg").wait_for()
        assert await preview.locator(".mermaid svg").evaluate("el => el.getBoundingClientRect().height > 50")
        assert len(mermaid_requests) == 1
        assert await preview.locator("table").count() == 1
        await page.locator(".noca-inline-entry").nth(19).get_by_title(re.compile("Toggle Preview")).focus()
        await page.keyboard.press("Enter")
        await expect(page.locator(".editor-preview-active")).to_have_count(2)
        # Idempotent mounting does not reset source, preview, undo, or other rows.
        await page.evaluate("NocaTestcaseExplanations.init(document)")
        assert await page.locator(".EasyMDEContainer").count() == 20
        await row.screenshot(path=f"/tmp/noca328-{module}-desktop.png")
        await page.set_viewport_size({"width": 320, "height": 800})
        assert await row.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        await row.screenshot(path=f"/tmp/noca328-{module}-mobile.png")
        # Form-associated controls keep working outside the form subtree.
        await page.locator("#tc_explanation_10").evaluate(
            "el => document.querySelector('#tc-add-form').after(el.closest('.noca-inline-entry'))"
        )
        await page.get_by_role("button", name="Save new test cases").click()
        await page.wait_for_load_state("networkidle")
        cases = await (arena_cases if module == "arena" else web_cases)(session, problem_id)
        assert len(cases) == 22
        assert cases[2].explanation.replace("\r\n", "\n") == _MARKDOWN.strip()
        assert [case.explanation for case in cases[3:]] == [f"**Explanation {i}**" for i in range(1, 20)]
        await page.goto(_ORIGIN + path, wait_until="networkidle")
        baseline_listeners = await page.evaluate("explanationListenerCount()")
        # A batch of 100 create/preview/remove cycles checks automatic disposal,
        # no stale async rendering, and no per-instance global listener growth.
        await page.evaluate("""async () => {
          for (let i = 0; i < 100; i++) {
            document.querySelector('#tc-add-row-btn').click();
            const row = document.querySelector('.noca-inline-entry');
            const field = row.querySelector('[data-testcase-explanation]');
            NocaTestcaseExplanations.get(field).setValue('```mermaid\\ngraph TD; A-->B\\n```');
            if (i % 10 === 0) row.querySelector('button.preview').click();
            row.querySelector('[data-tc-add-remove]').click();
          }
          await new Promise(resolve => setTimeout(resolve, 100));
        }""")
        assert await page.locator("#tc-add-row-btn").evaluate("el => el === document.activeElement")
        # An uncoordinated DOM replacement must also dispose detached instances.
        await page.evaluate("""() => {
          document.querySelector('#tc-add-row-btn').click();
          document.querySelector('.noca-inline-entry').remove();
        }""")
        await page.wait_for_function("NocaTestcaseExplanations.size === 0")
        assert await page.evaluate("explanationListenerCount()") == baseline_listeners
        assert await page.evaluate("NocaTestcaseExplanations.size") == 0
        assert await page.locator(".EasyMDEContainer").count() == 0
        assert errors == []
    finally:
        await page.close()
        await client.aclose()


@pytest.mark.parametrize("module", ["web", "arena"])
async def test_sparse_errors_failure_and_individual_editor(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    module: str,  # noqa: F811
) -> None:
    """Rejections retain sparse source; dependency failure blocks a destructive save."""
    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, module)
    page = await chromium.new_page()
    try:
        response = await client.post(
            path,
            data={
                "tc_in_0": " input ",
                "tc_out_0": " output ",
                "tc_explanation_0": "**valid**",
                "tc_explanation_2": "only explanation",
                "tc_in_3": "in",
                "tc_out_3": "out",
                "tc_explanation_3": " https://example.org ",
                "tc_is_sample_3": "true",
            },
        )
        assert response.status_code == 422
        await _load_document(page, client, path, response, module)
        dialogs = []

        async def keep_rejected(dialog: Dialog) -> None:
            dialogs.append(dialog.message)
            await dialog.dismiss()

        page.on("dialog", keep_rejected)
        await page.locator('a[href$="/edit"]').first.click()
        assert dialogs and "unsaved" in dialogs[-1]
        assert page.url.endswith(path)
        page.remove_listener("dialog", keep_rejected)
        assert await page.locator("[data-testcase-explanation]").count() == 3
        assert await page.input_value("#tc_in_0") == " input "
        assert await page.input_value("#tc_explanation_3") == " https://example.org "
        assert await page.locator("#tc_is_sample_3, #tc_sample_3").is_checked()
        await page.locator("#tc-add-row-btn").click()
        assert await page.locator("#tc_explanation_4").count() == 1
        await page.locator(".noca-inline-entry").nth(1).get_by_role("button", name="Remove").click()
        assert await page.locator("#tc_in_3").evaluate("el => el === document.activeElement")
        assert await page.locator("#tc-add-form").count() == 1
        # Dependency loss exposes source and leaves authoritative validation to the server.
        await page.evaluate("window.DOMPurify = undefined")
        assert await page.evaluate("NocaTestcaseExplanations.sync(document.querySelector('#tc-add-form'))")
        assert await page.locator("#tc_explanation_3").is_visible()
        assert await page.input_value("#tc_explanation_3") == " https://example.org "
        assert not await page.evaluate("""() => {
          const event = new Event('submit', {bubbles:true, cancelable:true});
          document.querySelector('#tc-add-form').dispatchEvent(event);
          return event.defaultPrevented;
        }""")
        cases = await (arena_cases if module == "arena" else web_cases)(session, problem_id)
        assert len(cases) == 2
        tc = cases[0]
        edit = (
            f"/admin/problems/{problem_id}/testcases/{tc.id}/edit"
            if module == "arena"
            else f"/c/{upcoming_contest.login_slug}/admin/problems/{problem_id}/test-cases/{tc.id}/edit"
        )
        # Reload restores dependencies and mounts stored single-case fields.
        page.on("dialog", lambda dialog: dialog.accept())
        await page.goto(_ORIGIN + edit, wait_until="networkidle")
        assert await page.locator("#tc-edit-form .EasyMDEContainer").count() == 1
        form = (
            {"input_content": "unchanged", "output_content": "out"}
            if module == "arena"
            else {"tc_in": "unchanged", "tc_out": "out"}
        )
        result = await client.post(edit, data=form | {"explanation": "  www.example.org  "})
        assert result.status_code == 422
        assert "  www.example.org  " in result.text
        cases = await (arena_cases if module == "arena" else web_cases)(session, problem_id)
        assert cases[0].explanation is None
    finally:
        await page.close()
        await client.aclose()


@pytest.mark.parametrize("module", ["web", "arena"])
async def test_interactive_drafts_refresh_dirty_guards_upload_discard_and_fallback(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    module: str,  # noqa: F811
) -> None:
    """Visibility refresh preserves undo; cancel keeps source and accepted discard releases editors."""
    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, module, interactive=True)
    page = await chromium.new_page()
    try:
        await _load_document(page, client, path, await client.get(path), module)
        await page.locator("#tc-add-row-btn").click()
        assert await page.locator("#tc_out_0, #tc_sample_0").count() == 0
        assert "Notes for judges" in await page.locator(".noca-inline-entry").inner_text()
        await _value(page, 0, "original")
        await _value(page, 0, "edited")
        # Hide and show the row, then exercise the back/forward layout-refresh hook.
        await page.locator(".noca-inline-entry").evaluate("el => el.hidden = true")
        await page.locator(".noca-inline-entry").evaluate("el => el.hidden = false")
        await page.evaluate('window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted:true}))')
        await page.locator("#tc_explanation_0").evaluate("""el => {
          const cm = NocaTestcaseExplanations.get(el).mde.codemirror;
          cm.undo();
          cm.replaceRange(' typed', {line:0, ch:8}, null, '+input');
        }""")
        assert await page.input_value("#tc_explanation_0") == "original typed"
        # Reordering saved cases replaces only their table, leaving drafts alive.
        handle = page.locator('[data-reorder-sortable="true"] .noca-drag-handle').first
        await handle.focus()
        await handle.press("ArrowDown")
        await page.wait_for_function(
            "document.querySelector('[data-reorder-sortable=true]').dataset.reorderInitialized === 'true'"
        )
        assert await page.input_value("#tc_explanation_0") == "original typed"
        # Typing solely in the enhanced field is enough to arm navigation guards.
        dialogs = []

        async def cancel(dialog: Dialog) -> None:
            dialogs.append(dialog.message)
            await dialog.dismiss()

        page.on("dialog", cancel)
        await page.locator('a[href$="/edit"]').first.click()
        assert dialogs and "unsaved" in dialogs[-1]
        assert page.url.endswith(path)
        payload = {"name": "case.zip", "mimeType": "application/zip", "buffer": b"not submitted"}
        await page.locator("#tc_add_zip").set_input_files(payload)
        assert await page.locator("#tc_add_zip").evaluate("el => el.files.length") == 0
        assert await page.input_value("#tc_explanation_0") == "original typed"
        assert await page.evaluate("NocaTestcaseExplanations.size") == 1
        page.remove_listener("dialog", cancel)
        page.once("dialog", lambda dialog: dialog.accept())
        await page.locator("#tc_add_zip").set_input_files(payload)
        assert await page.evaluate("NocaTestcaseExplanations.size") == 0
        assert await page.locator(".noca-inline-entry").count() == 0
        # A library blocked before initialization leaves a labelled textarea;
        # the source remains visible and can be submitted without the enhancement.
        await page.add_init_script("""Object.defineProperty(window, 'EasyMDE', {
          configurable: true, get: () => undefined, set: () => {}
        })""")
        page.on("dialog", lambda dialog: dialog.accept())
        await page.reload(wait_until="networkidle")
        await page.locator("#tc-add-row-btn").click()
        await page.locator("#tc_explanation_0").fill("preserved fallback")
        assert await page.locator("#tc_explanation_0").is_visible()
        assert await page.locator(".EasyMDEContainer").count() == 0
        assert await page.evaluate("NocaTestcaseExplanations.sync(document.querySelector('#tc-add-form'))")
        assert await page.input_value("#tc_explanation_0") == "preserved fallback"
        await page.locator("#tc_in_0").fill("fallback input")
        await page.get_by_role("button", name="Save new test cases").click()
        await page.wait_for_load_state("networkidle")
        cases = await (arena_cases if module == "arena" else web_cases)(session, problem_id)
        assert cases[-1].explanation == "preserved fallback"
    finally:
        await page.close()
        await client.aclose()


async def test_readonly_web_case_allows_preview_without_editing(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,  # noqa: F811
) -> None:
    """The real contest-state gate disables actions and typing while retaining preview."""
    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, "web")
    page = await chromium.new_page()
    try:
        case = (await web_cases(session, problem_id))[0]
        case.explanation = "**Stored** $x^2$"
        upcoming_contest.active = False
        await session.commit()
        path = path.split("/judgment")[0] + f"/test-cases/{case.id}/edit"
        await _load_document(page, client, path, await client.get(path), "web")
        pane = page.locator(".noca-explanation-editor")
        assert await pane.get_by_title(re.compile("^Bold")).is_disabled()
        await page.locator("#tc_explanation").evaluate("el => NocaTestcaseExplanations.get(el).mde.toggleBold()")
        assert await page.input_value("#tc_explanation") == "**Stored** $x^2$"
        await pane.get_by_title(re.compile("Toggle Preview")).click()
        await pane.locator(".editor-preview .katex").wait_for()
        assert await page.get_by_role("button", name="Save Test Case").count() == 0
    finally:
        await page.close()
        await client.aclose()
