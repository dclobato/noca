#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exercise real editor pages and enforcing CSP in Chromium without a live server.

HTTP requests go through the existing ASGI test apps; all image hosts are mocked.
The browser loads the shipped templates, editor adapters, scripts, and styles.
"""

from __future__ import annotations

import mimetypes
import re
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient, Response
from playwright.async_api import Browser, Page, Route, async_playwright
from playwright.async_api import Error as PlaywrightError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.security_headers import SecurityHeaderSettings, SecurityHeadersMiddleware
from tests.arena._admin_problem_app import OfflineValkeyRuntime, build_admin_app, create_user, login_token
from tests.arena.conftest import (
    _google_oauth_disabled_by_default,  # noqa: F401
    _reset_auth_fallback_limiters,  # noqa: F401
    _sqlite_arena_number,  # noqa: F401
)
from tests.arena.test_admin_problem_definition_save import _base_form as arena_form
from tests.arena.test_admin_problem_definition_save import _make_problem as arena_problem
from tests.web.test_contest_admin_problem_chooser import _build_app as web_app
from tests.web.test_contest_admin_problem_chooser import upcoming_contest  # noqa: F401
from tests.web.test_contest_admin_problem_definition_save import _base_form as web_form
from tests.web.test_contest_admin_problem_definition_save import _make_problem as web_problem
from web.models.contest import Contest
from web.models.users import UberAdmin

_ROOT = Path(__file__).resolve().parents[2]
_ORIGIN = "http://testserver"
_IMAGE = "https://editorial-image.example/graph.svg"
_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="800"><rect width="1600" height="800"/></svg>'
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def chromium() -> AsyncIterator[Browser]:
    """Launch Chromium independently of the credential-based live-server fixtures."""
    async with async_playwright() as play:
        try:
            browser = await play.chromium.launch(headless=True)
        except PlaywrightError as exc:
            pytest.skip(f"Chromium cannot launch here: {exc}")
        yield browser
        await browser.close()


async def _editor_client(
    session: AsyncSession,
    contest: Contest,
    actor: UberAdmin,
    module: str,
    state: str,
) -> tuple[AsyncClient, str, Response]:
    """Render a real create/edit page, including a failed-save response."""
    cookies = {}
    if module == "arena":
        from shared.enumerations import ArenaRole

        app = build_admin_app(session)
        judge = await create_user(
            session, email="browser-editor@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
        )
        cookies = {"arena_access_token": login_token(app, judge)}
        problem_id = await arena_problem(session, judge.id, cases=0)
        path = "/admin/problems/new/standard" if state == "create" else f"/admin/problems/{problem_id}/edit"
        form = arena_form()
    else:
        app = web_app(session, contest, actor)
        problem = await web_problem(session, contest)
        from web.config import settings as web_settings
        from web.services.problem_service.files import save_md_statement

        save_md_statement(problem.id, "Existing statement.", web_settings.PROBLEM_STATEMENT_DIR)
        path = f"/c/{contest.login_slug}/admin/problems/"
        path += "new/standard" if state == "create" else f"{problem.id}/edit"
        form = web_form()
    app.add_middleware(
        SecurityHeadersMiddleware,
        settings=SecurityHeaderSettings(enabled=True, csp_report_only=False, hsts_enabled=False),
    )
    client = AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN, cookies=cookies)
    if state == "rejected":
        response = await client.post(path, data=form | {"editorial": "[invalid](/relative)", "active_tab": "editorial"})
        assert response.status_code == 422
    else:
        response = await client.get(path)
        assert response.status_code == 200
    assert "X-NOCA-External-Images" not in response.headers
    assert "http: https:" in response.headers["Content-Security-Policy"]
    return client, path, response


async def _load_document(
    page: Page,
    client: AsyncClient,
    path: str,
    response: Response,
    module: str,
    submissions: list[Response] | None = None,
    asset_headers: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Serve ASGI responses and production assets while recording mocked image requests.

    ``asset_headers`` are added to every static asset served from disk, e.g. the
    application's CSP so a dedicated worker (whose own requests this route also
    intercepts) runs under the deployed policy.
    """
    images: list[dict[str, str]] = []
    initial = True
    roots = {
        "/static/vendor/": _ROOT / "shared/static/vendor",
        "/static/shared-css/": _ROOT / "shared/static/css",
        "/static/shared-js/": _ROOT / "shared/static/js",
        "/static/shared/js/": _ROOT / "shared/static/js",
        "/static/shared-img/": _ROOT / "shared/static/img",
        "/static/webfonts/": _ROOT / "shared/static/webfonts",
        "/static/css/": _ROOT / module / "static/css",
        "/static/js/": _ROOT / module / "static/js",
        "/static/img/": _ROOT / module / "static/img",
    }

    async def serve(route: Route) -> None:
        nonlocal initial
        request = route.request
        parts = urlsplit(request.url)
        if parts.hostname == "editorial-image.example":
            images.append(await request.all_headers())
            if parts.path == "/missing.png":
                await route.fulfill(status=404, content_type="text/plain", body="Image not found")
            else:
                await route.fulfill(status=200, content_type="image/svg+xml", body=_SVG)
            return
        if not request.url.startswith(_ORIGIN + "/"):
            await route.abort()
            return
        for prefix, root in roots.items():
            if parts.path.startswith(prefix):
                asset = (root / parts.path.removeprefix(prefix)).resolve()
                if asset.is_relative_to(root.resolve()) and asset.is_file():
                    await route.fulfill(
                        body=asset.read_bytes(),
                        headers=asset_headers or {},
                        content_type=mimetypes.guess_type(asset.name)[0] or "application/octet-stream",
                    )
                else:
                    await route.fulfill(status=404, body="missing asset")
                return
        if initial and parts.path == path and request.method == "GET":
            result = response
            initial = False
        else:
            headers = {"Content-Type": request.headers.get("content-type", "")} if request.method == "POST" else {}
            result = await client.request(
                request.method,
                parts.path,
                params=parts.query,
                content=request.post_data_buffer,
                headers=headers,
            )
            if request.method == "POST" and parts.path == path and submissions is not None:
                submissions.append(result)
            if result.status_code == 303:
                # A fulfilled redirect can escape Playwright interception. Keep
                # this in-process bridge on the saved editor; route tests cover
                # the server's redirect destination separately.
                destination = urlsplit(result.headers["location"]).path.split("/judgment", 1)[0]
                if not destination.endswith("/edit"):
                    destination += "/edit"
                result = await client.get(destination)
        headers = {
            key: value for key, value in result.headers.items() if key not in {"content-length", "content-encoding"}
        }
        await route.fulfill(status=result.status_code, headers=headers, body=result.content)

    await page.route("**/*", serve)
    await page.goto(_ORIGIN + path, wait_until="networkidle")
    return images


@pytest.mark.parametrize("module", ["web", "arena"])
@pytest.mark.parametrize("state", ["create", "edit", "rejected"])
async def test_editorial_toolbar_preview_mobile_and_csp(
    chromium: Browser,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    module: str,
    state: str,
) -> None:
    """Insertion and preview work at 320px; CSP permits images while blocking scripts and fetches."""
    client, path, response = await _editor_client(session, upcoming_contest, uberadmin, module, state)
    try:
        page = await chromium.new_page(viewport={"width": 1440, "height": 1000})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        submissions: list[Response] = []
        requests = await _load_document(page, client, path, response, module, submissions)
        await page.locator("#tab-editorial .CodeMirror").wait_for(state="attached")
        await page.locator('[data-tab-value="editorial"]').click()
        pane = page.locator("#tab-editorial")
        link = pane.get_by_title(re.compile(r"Create Link"))
        image = pane.get_by_title(re.compile(r"Insert Image"))
        assert await link.count() == await image.count() == 1
        statement = page.locator("#tab-statement")
        assert await statement.get_by_title(re.compile(r"Create Link|Insert Image")).count() == 0
        cm = pane.locator(".CodeMirror")
        await cm.evaluate("el => el.CodeMirror.setValue('')")
        await link.click()
        assert "](https://)" in await page.input_value("#editorial-md-editor")
        await cm.evaluate("el => el.CodeMirror.setValue('')")
        await image.focus()
        await page.keyboard.press("Enter")
        assert "![" in await page.input_value("#editorial-md-editor")
        markdown = (
            f"[Guide](https://editorial.example/guide)\n\n![Large graph]({_IMAGE})\n\n"
            "![Missing graph](https://editorial-image.example/missing.png)\n\nText after images.\n\n"
            "$x^2$\n\n::: table-align center\n\n| Value |\n| --- |\n| 1 |\n\n"
            "```python\nprint('literal')\n```\n\n```mermaid\nflowchart LR\n A --> B\n```"
        )
        await cm.evaluate("(el, text) => el.CodeMirror.setValue(text)", markdown)
        await pane.get_by_title(re.compile(r"Toggle Preview")).click()
        preview = pane.locator(".editor-preview-active")
        await preview.locator("img").first.wait_for()
        await page.wait_for_function("document.querySelector('.editor-preview img').naturalWidth === 1600")
        await preview.locator(".katex").first.wait_for()
        await preview.locator(".mermaid svg").wait_for()
        assert await preview.locator("table").get_attribute("class") == "noca-markdown-table-align-center"
        assert "print('literal')" in await preview.locator("code.language-python").inner_text()
        assert requests and all("referer" not in headers and "authorization" not in headers for headers in requests)
        assert await preview.locator("a").get_attribute("href") == "https://editorial.example/guide"
        assert await preview.locator("img").first.get_attribute("loading") == "lazy"
        for width in (1440, 320):
            await page.set_viewport_size({"width": width, "height": 1000})
            await preview.scroll_into_view_if_needed()
            assert await preview.locator("img").first.evaluate("el => el.width <= el.parentElement.clientWidth")
            assert await preview.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            if state == "create":
                await page.screenshot(path=f"/tmp/noca-editorial-{module}-{width}.png")
        assert "Text after images." in await preview.inner_text()
        missing = preview.locator('img[alt="Missing graph"]')
        await missing.scroll_into_view_if_needed()
        await page.wait_for_function("""() => {
            const image = document.querySelector('img[alt="Missing graph"]');
            return image.complete && image.naturalWidth === 0;
        }""")
        await page.evaluate("""() => {
            window.violations = [];
            document.addEventListener('securitypolicyviolation', event => {
                window.violations.push(event.effectiveDirective);
            });
            const script = document.createElement('script');
            script.src = 'https://editorial-image.example/probe.js';
            document.body.append(script);
            fetch('https://editorial-image.example/probe').catch(() => {});
        }""")
        await page.wait_for_function(
            "window.violations.includes('script-src-elem') && window.violations.includes('connect-src')"
        )
        assert not errors
        await page.set_viewport_size({"width": 1440, "height": 1000})
        if state != "create":
            dialogs: list[str] = []
            page.once("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss())[1])
            await page.locator(".noca-problem-save-bar a").first.click()
            assert dialogs and "unsaved" in dialogs[0].lower()
        await page.locator('[data-tab-value="statement"]').click()
        await statement.locator(".CodeMirror").evaluate("el => el.CodeMirror.setValue('Find the sum of two numbers.')")
        await page.locator('[data-tab-value="metadata"]').click()
        await page.locator("#title").fill("Editorial browser save")
        async with page.expect_response(
            lambda result: result.request.method == "POST" and urlsplit(result.url).path == path
        ):
            await page.locator('.noca-problem-save-bar button[type="submit"]').first.click()
        await page.wait_for_load_state("networkidle")
        assert submissions and submissions[-1].status_code == 303, [item.text for item in submissions]
        destination = urlsplit(submissions[-1].headers["location"]).path
        edit_path = destination.split("/judgment", 1)[0]
        if not edit_path.endswith("/edit"):
            edit_path += "/edit"
        await page.goto(_ORIGIN + edit_path, wait_until="networkidle")
        assert await page.input_value("#editorial-md-editor") == markdown
        await page.reload(wait_until="networkidle")
        assert await page.input_value("#editorial-md-editor") == markdown
        await page.close()
    finally:
        await client.aclose()


async def test_editorial_viewer_images_and_default_csp(chromium: Browser, session: AsyncSession) -> None:
    """The standalone viewer loads images without referrers; ordinary pages enforce default img-src."""
    from shared.enumerations import ArenaEditorialReleasePolicy, ArenaRole
    from tests.arena.test_arena_problem_detail_routes import (
        _build_problem_detail_app,
        _create_enabled_problem,
        _create_user,
        _login_token,
    )

    app = _build_problem_detail_app(session)
    app.state.valkey_runtime = OfflineValkeyRuntime()
    app.add_middleware(
        SecurityHeadersMiddleware,
        settings=SecurityHeaderSettings(enabled=True, csp_report_only=False, hsts_enabled=False),
    )
    user = await _create_user(session, name="Reader", email="viewer-browser@test.example", role=ArenaRole.ARENA_JUDGE)
    problem = await _create_enabled_problem(session, user, title="Browser viewer")
    problem.editorial = f"[Guide](https://editorial.example/guide)\n\n![Graph]({_IMAGE})"
    problem.editorial_release_policy = ArenaEditorialReleasePolicy.ALWAYS
    await session.commit()
    number = problem.arena_number
    path = f"/problems/{number}/editorial"
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=_ORIGIN,
        cookies={"arena_access_token": _login_token(app, user)},
    ) as client:
        response = await client.get(path)
        page = await chromium.new_page(viewport={"width": 320, "height": 900})
        requests = await _load_document(page, client, path, response, "arena")
        await page.wait_for_function("document.querySelector('.noca-markdown img').naturalWidth === 1600")
        assert requests and all("referer" not in headers and "authorization" not in headers for headers in requests)
        assert await page.locator(".noca-markdown img").get_attribute("referrerpolicy") == "no-referrer"
        assert await page.locator(".noca-markdown").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        ordinary = await page.goto(f"{_ORIGIN}/problems/{number}", wait_until="networkidle")
        assert ordinary is not None
        assert "http: https:" not in ordinary.headers["content-security-policy"]
        before = len(requests)
        await page.evaluate(
            """source => {
            window.violations = [];
            document.addEventListener('securitypolicyviolation', event => {
                window.violations.push(event.effectiveDirective);
            });
            const image = document.createElement('img');
            image.src = source;
            document.body.append(image);
        }""",
            _IMAGE,
        )
        await page.wait_for_function("window.violations.includes('img-src')")
        assert len(requests) == before
        await page.close()


async def test_editorial_validator_agrees_with_browser_autolinks(chromium: Browser) -> None:
    """Compare policy decisions with actual links, including escaped text and trailing punctuation."""
    from shared.problem_statement_markdown import validate_editorial_content

    cases = [
        ("me@example.org", False, ["mailto:me@example.org"]),
        (r"me\@example.org", True, []),
        ("me&#64;example.org", True, []),
        ("ftp&#58;//example.org", True, []),
        ("ftp://example.org/file", False, ["ftp://example.org/file"]),
        ("FTP://EXAMPLE.ORG/file", False, ["FTP://EXAMPLE.ORG/file"]),
        ("https://user:secret@localhost/x", False, ["https://user:secret@localhost/x"]),
        ("https://user&#64;example.org", False, ["https://user@example.org"]),
        ("https://example.org/contact/me@example.org", True, ["https://example.org/contact/me@example.org"]),
        ("https://example.org:8080.", True, ["https://example.org:8080"]),
        ("https://example.org:8080,", True, ["https://example.org:8080"]),
        ("https://example.org:8080)", True, ["https://example.org:8080"]),
        ("www.example.org", True, ["http://www.example.org"]),
        ("![me@example.org](https://example.org/image.png)", True, []),
        ("![Contact [email](mailto:me@example.org)](https://example.org/image.png)", True, []),
    ]
    page = await chromium.new_page()
    for name in ("vendor/marked.min.js", "vendor/purify.min.js", "js/noca-markdown.js"):
        await page.add_script_tag(path=str(_ROOT / "shared/static" / name))
    for source, accepted, expected in cases:
        assert (validate_editorial_content(source) == []) is accepted, source
        links = await page.evaluate(
            """source => {
            const template = document.createElement('template');
            template.innerHTML = NocaMarkdown.toHtml(source, {editorial: true});
            return Array.from(template.content.querySelectorAll('a'), a => a.getAttribute('href'));
        }""",
            source,
        )
        assert links == expected, source
    unsafe = (
        '<img src="https://editorial-image.example/missing.png" onerror="window.editorialScriptRan=true">'
        '<script>window.editorialScriptRan=true</script><a href="javascript:alert(1)">Unsafe</a>'
    )
    assert validate_editorial_content(unsafe)
    await page.route("**/*", lambda route: route.abort())
    result = await page.evaluate(
        """source => {
        window.editorialScriptRan = false;
        const host = document.createElement('div');
        host.innerHTML = NocaMarkdown.toHtml(source, {editorial: true});
        document.body.append(host);
        host.querySelectorAll('img').forEach(image => image.dispatchEvent(new Event('error')));
        return {
            executed: window.editorialScriptRan,
            unsafe: host.querySelectorAll('script, iframe, [onerror], [onload]').length,
            destination: host.querySelector('a').getAttribute('href')
        };
    }""",
        unsafe,
    )
    assert result == {"executed": False, "unsafe": 0, "destination": None}
    await page.close()


async def test_read_only_editorial_prevents_toolbar_changes(
    chromium: Browser,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
) -> None:
    """A running contest's read-only editorial also disables the new insertion actions."""
    from datetime import UTC, datetime, timedelta

    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=1)
    client, path, response = await _editor_client(session, upcoming_contest, uberadmin, "web", "edit")
    try:
        page = await chromium.new_page()
        await _load_document(page, client, path, response, "web")
        await page.locator('[data-tab-value="editorial"]').click()
        pane = page.locator("#tab-editorial")
        assert await page.locator("#editorial-md-editor").is_disabled()
        assert await pane.locator(".CodeMirror").evaluate("el => el.CodeMirror.getOption('readOnly')")
        assert await pane.get_by_title(re.compile("Create Link")).is_disabled()
        assert await pane.get_by_title(re.compile("Insert Image")).is_disabled()
        assert await pane.get_by_title(re.compile("Toggle Preview")).is_enabled()
        await page.close()
    finally:
        await client.aclose()
