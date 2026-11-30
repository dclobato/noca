#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A checker sample's Markdown explanation renders beside a PDF statement (#13, F20).

The page has no Markdown statement, so only the output-checker sample card's
explanation asks for the Markdown vendors. The page is rendered by its real
route and template under the enforced Content-Security-Policy and loaded in
Chromium, where the shared pipeline must turn the explanation into markup.
"""

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.async_api import Browser
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.security_headers import SecurityHeaderSettings, SecurityHeadersMiddleware, _build_csp
from tests.browser.test_editorial_ui import _ORIGIN, _load_document, chromium  # noqa: F401
from web.models.contest import Contest
from web.models.users import UberAdmin

pytestmark = pytest.mark.asyncio

_ENFORCED = SecurityHeaderSettings(enabled=True, csp_report_only=False, hsts_enabled=False)
_CSP_HEADERS = {"Content-Security-Policy": _build_csp()}


async def test_a_checker_explanation_renders_beside_a_pdf_statement(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
) -> None:
    from tests.web.test_web_public_checker_samples import _app, _problem
    from web.config import settings as web_settings
    from web.services.problem_service.files import save_problem_statement

    problem_id = await _problem(session, running_contest, [(b"1 2\n", b"3\n", True, "Because **one** plus *two*.")])
    save_problem_statement(problem_id, b"%PDF-1.4\n%%EOF\n", web_settings.PROBLEM_STATEMENT_DIR)
    app = _app(session, running_contest, uberadmin)
    app.add_middleware(SecurityHeadersMiddleware, settings=_ENFORCED)
    path = f"/c/{running_contest.login_slug}/problems/A"
    async with AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as client:
        response = await client.get(path)
        assert response.status_code == 200, response.text[:500]
        assert 'type="application/pdf"' in response.text
        page = await chromium.new_page()
        try:
            await _load_document(page, client, path, response, "web", asset_headers=_CSP_HEADERS)
            explanation = page.locator(".noca-tc-explanation.noca-markdown").first
            await explanation.locator("strong").wait_for(timeout=10_000)
            assert await explanation.locator("strong").inner_text() == "one"
            assert await explanation.locator("em").inner_text() == "two"
            assert "**" not in await explanation.inner_text()
        finally:
            await page.close()
