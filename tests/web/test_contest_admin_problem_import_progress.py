#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Template wiring of the import-progress enhancement on the Contest import page.

The page must keep posting natively without JavaScript (303 plus flash), so
these tests only pin the markup the shared ``problem-import-progress.js``
script attaches to: the ``data-import-progress`` form, its labels, the status
region, the script include, and the untouched disabled state of a contest
that is not editable.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.web.test_contest_admin_problem_chooser import _build_app
from web.models.contest import Contest
from web.models.users import UberAdmin


@pytest_asyncio.fixture
async def upcoming_contest(session: AsyncSession, uberadmin: UberAdmin) -> Contest:
    contest = Contest(
        contest_name="Import Progress Contest",
        contest_url="http://import-progress.example.com",
        login_slug="import-progress-contest",
        start_time=datetime.now(UTC) + timedelta(hours=2),
        duration_minutes=120,
        stop_answers_after=120,
        stop_updating_scoreboard=120,
        clarifications_timeout_minutes=10,
        created_by_uberadmin_id=uberadmin.id,
    )
    session.add(contest)
    await session.flush()
    return contest


@pytest_asyncio.fixture
async def running_contest(session: AsyncSession, uberadmin: UberAdmin) -> Contest:
    contest = Contest(
        contest_name="Import Progress Running Contest",
        contest_url="http://import-progress-running.example.com",
        login_slug="import-progress-running-contest",
        start_time=datetime.now(UTC) - timedelta(hours=1),
        duration_minutes=180,
        stop_answers_after=180,
        stop_updating_scoreboard=180,
        clarifications_timeout_minutes=10,
        created_by_uberadmin_id=uberadmin.id,
    )
    session.add(contest)
    await session.flush()
    return contest


@pytest_asyncio.fixture
async def client(session: AsyncSession, upcoming_contest: Contest, uberadmin: UberAdmin) -> AsyncClient:
    app = _build_app(session, upcoming_contest, uberadmin)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False)


@pytest.mark.asyncio
async def test_import_form_carries_the_progress_hook_and_labels(client: AsyncClient, upcoming_contest: Contest) -> None:
    """The form opts into the enhancement and ships every label it can show."""
    response = await client.get(f"/c/{upcoming_contest.login_slug}/admin/problems/import")

    assert response.status_code == 200
    markup = response.text
    assert 'id="import-form"' in markup
    assert "data-import-progress" in markup
    assert 'data-import-progress-region="import-progress-region"' in markup
    for label in (
        "data-label-uploading",
        "data-label-processing",
        "data-label-network-error",
        "data-label-generic-error",
        "data-label-too-large",
        "data-label-cancel",
        "data-label-cancelled",
    ):
        assert label in markup
    # The 413 fallback must cite the application ceiling without blaming it
    # for the lower limit an edge proxy may enforce.
    assert "256 MiB" in markup


@pytest.mark.asyncio
async def test_import_form_keeps_the_native_post_contract(client: AsyncClient, upcoming_contest: Contest) -> None:
    """Without JavaScript the same form must still post multipart natively."""
    response = await client.get(f"/c/{upcoming_contest.login_slug}/admin/problems/import")

    markup = response.text
    assert 'method="post"' in markup
    assert 'enctype="multipart/form-data"' in markup
    assert f'action="http://test/c/{upcoming_contest.login_slug}/admin/problems/import"' in markup
    assert 'type="file"' in markup
    assert "required" in markup
    assert "onsubmit" not in markup


@pytest.mark.asyncio
async def test_import_page_renders_the_hidden_status_region(client: AsyncClient, upcoming_contest: Contest) -> None:
    """The status region starts hidden and carries the roles the script drives."""
    response = await client.get(f"/c/{upcoming_contest.login_slug}/admin/problems/import")

    markup = response.text
    assert 'id="import-progress-region"' in markup
    assert "data-import-progress-status" in markup
    assert "hidden" in markup
    assert "data-import-progress-bar-wrap" in markup
    assert "data-import-progress-bar" in markup
    assert 'role="progressbar"' in markup
    assert 'aria-label="Package upload progress"' in markup
    assert 'aria-valuemin="0"' in markup
    assert 'aria-valuemax="100"' in markup
    assert 'aria-valuenow="0"' in markup
    assert "data-import-progress-spinner" in markup
    assert "spinner-border" in markup
    assert "data-import-progress-status-text" in markup
    assert 'role="status"' in markup
    assert 'aria-live="polite"' in markup
    assert "data-import-progress-alert" in markup


@pytest.mark.asyncio
async def test_import_page_loads_the_shared_progress_script(client: AsyncClient, upcoming_contest: Contest) -> None:
    """The shared script is included through the versioned static URL."""
    response = await client.get(f"/c/{upcoming_contest.login_slug}/admin/problems/import")

    assert "problem-import-progress.js?v=" in response.text


@pytest.mark.asyncio
async def test_status_region_lives_outside_the_busy_form(client: AsyncClient, upcoming_contest: Contest) -> None:
    """The live region cannot sit inside the form that carries aria-busy."""
    response = await client.get(f"/c/{upcoming_contest.login_slug}/admin/problems/import")

    markup = response.text
    form_start = markup.index("data-import-progress")
    region_start = markup.index('id="import-progress-region"')
    assert "</form>" in markup[form_start:region_start]


@pytest.mark.asyncio
async def test_status_region_offers_a_real_cancel_button(client: AsyncClient, upcoming_contest: Contest) -> None:
    """Cancelling is a type=button control, hidden until an attempt starts."""
    response = await client.get(f"/c/{upcoming_contest.login_slug}/admin/problems/import")

    region_markup = response.text.split('id="import-progress-region"', 1)[1]
    assert "data-import-progress-cancel" in region_markup
    assert 'type="button"' in region_markup


@pytest.mark.asyncio
async def test_locked_contest_keeps_controls_disabled_and_the_markup_intact(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    """A contest that is not editable renders disabled controls; the progress
    markup must not re-enable or hide that state."""
    app = _build_app(session, running_contest, uberadmin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False) as client:
        response = await client.get(f"/c/{running_contest.login_slug}/admin/problems/import")

    assert response.status_code == 200
    markup = response.text
    form_markup = markup.split('id="import-form"', 1)[1].split("</form>", 1)[0]
    assert form_markup.count("disabled") == 2
    assert "data-import-progress-status" not in form_markup
    assert 'id="import-progress-region"' in markup
    assert "data-import-progress-status" in markup
    assert "problem-import-progress.js?v=" in markup
