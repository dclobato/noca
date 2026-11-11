#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Graphviz diagrams on real Web and Arena pages (#374).

Each page is rendered in-process by its real route and template, with the
application's enforced Content-Security-Policy, and loaded through
``_load_document``. Its page route also intercepts the dedicated worker's own
requests (the worker script and the Viz.js file it imports), so static assets
are served with the same CSP: a worker obeys the policy of its own script
response, and WebAssembly compiles only if that policy allows it.
"""

import re
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.async_api import Browser, Page
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.security_headers import SecurityHeaderSettings, SecurityHeadersMiddleware, _build_csp
from tests.arena._admin_problem_app import OfflineValkeyRuntime
from tests.arena.conftest import (  # noqa: F401
    _google_oauth_disabled_by_default,
    _reset_auth_fallback_limiters,
    _sqlite_arena_number,
)
from tests.browser.test_editorial_ui import _ORIGIN, _load_document, chromium  # noqa: F401
from tests.browser.test_explanation_editor_ui import _client, _value
from tests.web.test_contest_admin_problem_chooser import upcoming_contest  # noqa: F401
from web.models.contest import Contest
from web.models.users import UberAdmin

pytestmark = pytest.mark.asyncio

_DIAGRAM = "```dot\ndigraph { Alpha -> Beta }\n```"
_ENFORCED = SecurityHeaderSettings(enabled=True, csp_report_only=False, hsts_enabled=False)


_CSP_HEADERS = {"Content-Security-Policy": _build_csp()}


def _record_worker(page: Page) -> list[str]:
    """Record the Graphviz worker and Viz.js requests, including the worker's own."""
    seen: list[str] = []
    page.context.on(
        "request",
        lambda request: (
            seen.append(urlsplit(request.url).path.rsplit("/", 1)[-1])
            if re.search(r"/(noca-graphviz-worker|viz-global)\.js", request.url)
            else None
        ),
    )
    return seen


async def _assert_drawn(page: Page, seen: list[str]) -> None:
    """A Graphviz figure appears, drawn by the worker that loaded Viz.js."""
    await page.locator("figure.noca-graphviz svg").first.wait_for(timeout=20_000)
    assert "Alpha" in await page.locator("figure.noca-graphviz").first.inner_text()
    assert {"noca-graphviz-worker.js", "viz-global.js"} <= set(seen)
    assert await page.evaluate("typeof window.Viz") == "undefined", "Viz.js ran in the worker, not the page"


async def test_arena_published_statement_draws_a_diagram(chromium: Browser, session: AsyncSession) -> None:  # noqa: F811
    """The Arena problem page draws a DOT block from the statement."""
    from shared.enumerations import ArenaRole
    from tests.arena.test_arena_problem_detail_routes import (
        _build_problem_detail_app,
        _create_enabled_problem,
        _create_user,
        _login_token,
    )

    app = _build_problem_detail_app(session)
    app.state.valkey_runtime = OfflineValkeyRuntime()
    app.add_middleware(SecurityHeadersMiddleware, settings=_ENFORCED)
    user = await _create_user(session, name="Reader", email="graphviz-page@test.example", role=ArenaRole.ARENA_JUDGE)
    problem = await _create_enabled_problem(session, user, title="Graphviz page")
    problem.problem_statement = f"Find the path.\n\n{_DIAGRAM}"
    await session.commit()
    path = f"/problems/{problem.arena_number}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=_ORIGIN, cookies={"arena_access_token": _login_token(app, user)}
    ) as client:
        response = await client.get(path)
        assert response.status_code == 200
        page = await chromium.new_page()
        try:
            seen = _record_worker(page)
            await _load_document(page, client, path, response, "arena", asset_headers=_CSP_HEADERS)
            await _assert_drawn(page, seen)
        finally:
            await page.close()


async def test_web_published_announcement_draws_a_diagram(chromium: Browser, session: AsyncSession) -> None:  # noqa: F811
    """A Web announcement, which allows links in Markdown, draws its DOT block too."""
    from tests.web.test_announcement_routes import _build_app, _publish

    row = await _publish(session, body=f"Rules changed.\n\n{_DIAGRAM}")
    app, _ = _build_app(session)
    app.add_middleware(SecurityHeadersMiddleware, settings=_ENFORCED)
    path = f"/announcements/{row.id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as client:
        response = await client.get(path)
        assert response.status_code == 200
        page = await chromium.new_page()
        try:
            seen = _record_worker(page)
            await _load_document(page, client, path, response, "web", asset_headers=_CSP_HEADERS)
            await _assert_drawn(page, seen)
        finally:
            await page.close()


async def test_web_print_page_draws_a_diagram(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
) -> None:
    """The browser print view of a Web problem draws a DOT block from the statement."""
    from tests.web.test_contest_problems_route import _build_app, _create_problem
    from web.config import settings as web_settings
    from web.dependencies import ContestContext
    from web.services.problem_service.files import save_md_statement

    problem = await _create_problem(session, upcoming_contest)
    save_md_statement(problem.id, f"Find the path.\n\n{_DIAGRAM}", web_settings.PROBLEM_STATEMENT_DIR)
    await session.commit()
    app = _build_app(ContestContext(contest=upcoming_contest, session=session, actor=uberadmin))
    app.add_middleware(SecurityHeadersMiddleware, settings=_ENFORCED)
    path = f"/c/{upcoming_contest.login_slug}/problems/A/print"
    async with AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as client:
        response = await client.get(path)
        assert response.status_code == 200, response.text[:500]
        page = await chromium.new_page()
        try:
            seen = _record_worker(page)
            await _load_document(page, client, path, response, "web", asset_headers=_CSP_HEADERS)
            await _assert_drawn(page, seen)
        finally:
            await page.close()


@pytest.mark.parametrize("module", ["web", "arena"])
async def test_explanation_preview_draws_a_diagram(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    module: str,
) -> None:
    """The test-case explanation editor's preview draws DOT and reports invalid DOT to the author."""
    client, path, _ = await _client(session, upcoming_contest, uberadmin, module)
    page = await chromium.new_page()
    try:
        seen = _record_worker(page)
        await _load_document(page, client, path, await client.get(path), module, asset_headers=_CSP_HEADERS)
        await page.locator("#tc-add-row-btn").click()
        row = page.locator(".noca-inline-entry").first
        await _value(page, 0, f"Why:\n\n{_DIAGRAM}")
        await row.get_by_title(re.compile("Toggle Preview")).click()
        await _assert_drawn(page, seen)
        await row.get_by_title(re.compile("Toggle Preview")).click()
        await _value(page, 0, "```dot\ndigraph { Alpha -> \n```")
        await row.get_by_title(re.compile("Toggle Preview")).click()
        error = row.locator(".editor-preview .noca-graphviz-error")
        await error.wait_for()
        assert "syntax error" in (await error.inner_text()).lower()
    finally:
        await page.close()
        await client.aclose()
