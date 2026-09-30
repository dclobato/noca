#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Drive real HTMX swaps against the actual route without a development login."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.web.test_scoreboard_route import _build_app, _create_site, _snapshot
from web.dependencies import ContestContext
from web.models.contest import Contest
from web.models.users import User
from web.routes import contest_score

pytestmark = pytest.mark.asyncio


async def test_scoreboard_crosses_freeze_preserves_site_and_receives_final_release(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    another_team_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polling replaces status and timestamp, keeps its site, then stops on final."""
    play = pytest.importorskip("playwright.async_api")
    site = await _create_site(session, running_contest, "North")
    await _create_site(session, running_contest, "South")
    team_user.site_id = site.id
    await session.flush()
    now = datetime.now(UTC)
    running_contest.start_time = now - timedelta(minutes=1)
    running_contest.stop_updating_scoreboard = 2
    app = _build_app(ContestContext(contest=running_contest, session=session, actor=team_user))
    phase = {"name": "live"}
    requests: list[str] = []
    snapshot = _snapshot(team_user, another_team_user)

    async def _current(*args: Any, **kwargs: Any) -> Any:
        """Give each server-rendered phase its own metadata."""
        snapshot.is_frozen = phase["name"] == "frozen"
        snapshot.generated_at = {"live": "LIVE-TIMESTAMP", "frozen": "FROZEN-TIMESTAMP", "final": "FINAL-TIMESTAMP"}[
            phase["name"]
        ]
        return snapshot

    monkeypatch.setattr(contest_score._service, "get_cached_or_compute", _current)
    monkeypatch.setattr(contest_score._service, "get_or_compute_final", _current)
    # The display cache intentionally stays uncached in this isolated app.
    app.state.valkey_runtime = type("Runtime", (), {"get": AsyncMock(return_value=None), "set": AsyncMock()})()
    import web.models.contest as contest_module

    reference = {"now": now}
    monkeypatch.setattr(contest_module, "_match_datetime_kind", lambda start: reference["now"])
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        play.async_playwright() as playwright,
    ):
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Install Playwright Chromium to run this isolated browser regression")
        browser = await playwright.chromium.launch(args=["--no-sandbox"])
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def _serve(route: Any) -> None:
            """Serve real local templates and assets through ASGI."""
            url = route.request.url
            if not url.startswith("http://testserver/"):
                await route.fulfill(status=200, body="")
                return
            if "/scoreboard/" in url:
                requests.append(url)
            response = await client.get(url)
            await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        await page.route("**/*", _serve)
        await page.clock.install()
        await page.goto(f"http://testserver/c/{running_contest.login_slug}/scoreboard/?site_id={site.id}")
        region = page.locator("#scoreboard-live")
        await play.expect(region).to_contain_text("LIVE-TIMESTAMP")
        await play.expect(page.get_by_role("link", name="My site only")).to_have_attribute("aria-current", "page")

        phase["name"] = "frozen"
        reference["now"] = now + timedelta(minutes=2)
        await page.clock.fast_forward(31_000)
        await play.expect(region).to_contain_text("FROZEN-TIMESTAMP")
        await play.expect(region).to_contain_text("Scoreboard Frozen")
        await play.expect(region.locator(".noca-scoreboard-live-marker")).to_have_count(0)
        await play.expect(page.get_by_role("link", name="My site only")).to_have_attribute("aria-current", "page")

        reference["now"] = running_contest.end_time + timedelta(seconds=1)
        await page.clock.fast_forward(31_000)
        await play.expect(region).to_have_attribute("hx-trigger", "every 60s")
        # Let HTMX finish settling the swap and register the new poll timer.
        await page.clock.run_for(300)
        running_contest.release_scoreboard_after_end = True
        phase["name"] = "final"
        await page.clock.fast_forward(61_000)
        await play.expect(region).to_contain_text("FINAL-TIMESTAMP")
        await play.expect(region).to_contain_text("Contest Final Scoreboard")
        assert await region.get_attribute("hx-get") is None
        assert len(requests) >= 4
        assert all(f"site_id={site.id}" in url for url in requests)
        await page.clock.run_for(300)
        final_request_count = len(requests)
        await page.clock.fast_forward(120_000)
        assert len(requests) == final_request_count
        assert not errors
        await browser.close()
