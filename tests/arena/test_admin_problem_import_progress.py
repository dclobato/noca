#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Template wiring of the import-progress enhancement on the Arena import page.

The page must keep posting natively without JavaScript (303 plus flash), so
these tests only pin the markup the shared ``problem-import-progress.js``
script attaches to: the ``data-import-progress`` form, its labels, the status
region, and the script include.
"""

import pytest
from _admin_problem_app import build_admin_app, create_user, login_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models.arena_problems  # noqa: F401
import arena.models.arena_submissions  # noqa: F401
import arena.models.arena_users  # noqa: F401
from shared.enumerations import ArenaRole


async def _get_import_page(session: AsyncSession, email: str) -> str:
    app = build_admin_app(session)
    judge = await create_user(session, email=email, role=ArenaRole.ARENA_JUDGE, can_edit=True)
    token = login_token(app, judge)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", cookies={"arena_access_token": token}
    ) as client:
        response = await client.get("/admin/problems/import")
    assert response.status_code == 200
    return response.text


@pytest.mark.asyncio
async def test_import_form_carries_the_progress_hook_and_labels(session: AsyncSession) -> None:
    """The form opts into the enhancement and ships every label it can show."""
    markup = await _get_import_page(session, "jprog1@test.example")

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
async def test_import_form_keeps_the_native_post_contract(session: AsyncSession) -> None:
    """Without JavaScript the same form must still post multipart natively."""
    markup = await _get_import_page(session, "jprog2@test.example")

    assert 'method="post"' in markup
    assert 'enctype="multipart/form-data"' in markup
    assert 'action="http://testserver/admin/problems/import"' in markup
    assert 'type="file"' in markup
    assert "required" in markup
    assert "onsubmit" not in markup


@pytest.mark.asyncio
async def test_import_page_renders_the_hidden_status_region(session: AsyncSession) -> None:
    """The status region starts hidden and carries the roles the script drives."""
    markup = await _get_import_page(session, "jprog3@test.example")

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
async def test_status_region_lives_outside_the_busy_form(session: AsyncSession) -> None:
    """The live region cannot sit inside the form that carries aria-busy."""
    markup = await _get_import_page(session, "jprog5@test.example")

    form_start = markup.index("data-import-progress")
    region_start = markup.index('id="import-progress-region"')
    assert "</form>" in markup[form_start:region_start]


@pytest.mark.asyncio
async def test_status_region_offers_a_real_cancel_button(session: AsyncSession) -> None:
    """Cancelling is a type=button control, hidden until an attempt starts."""
    markup = await _get_import_page(session, "jprog6@test.example")

    region_markup = markup.split('id="import-progress-region"', 1)[1]
    assert "data-import-progress-cancel" in region_markup
    assert 'type="button"' in region_markup


@pytest.mark.asyncio
async def test_import_page_loads_the_shared_progress_script(session: AsyncSession) -> None:
    """The shared script is included through the versioned static URL."""
    markup = await _get_import_page(session, "jprog4@test.example")

    assert "problem-import-progress.js?v=" in markup
