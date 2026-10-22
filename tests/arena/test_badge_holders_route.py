#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for ``GET /badges/{badge_key}/holders.json`` and the profile modal that fetches it.

The app is the profile test app built with the same app-level dependencies and
error handlers ``arena/main.py`` registers, so the global authentication gate
and the per-request account gates run as in production. Requests send
``Accept: application/json``, exactly as ``arena-badge-holders.js`` does.
"""

from __future__ import annotations

import base64
import logging
import re
from datetime import UTC, datetime
from functools import partial
from typing import Any
from urllib.parse import urlparse

import pytest
from dateutil.relativedelta import relativedelta
from fastapi import Depends, FastAPI
from fastapi.responses import Response
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.dependencies.access_control import enforce_arena_authentication
from arena.dependencies.required_announcements import load_pending_required_announcement
from arena.error_handlers import register_error_handlers
from arena.models.arena_users import ArenaUser
from arena.routes.admin_users import admin_user_profile
from arena.services import badge_holders_service
from shared.db_schema.arena import arena_users
from shared.enumerations import ArenaRole
from shared.services.imageprocessing_service import ImageProcessingConfig, ImageProcessingService
from tests.arena import test_arena_user_profile_routes as profile_tests
from tests.arena._badge_holder_helpers import (
    VISIBLE_CASES,
    anchor_submission,
    award,
    new_user,
    utc_today,
    visibility_matrix,
)
from tests.arena.test_admin_users import _build_admin_app, _make_request

_JSON = {"Accept": "application/json"}
_BROWSER = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nbadge-holder-photo").decode()
_HOLDERS = "/badges/helloworld/holders.json"
_ADMIN_NAV = frozenset(
    {
        "arena_admin_affiliation_list",
        "arena_admin_category_list",
        "arena_admin_dashboard",
        "arena_admin_dashboard_ai_usage",
        "arena_admin_dashboard_login_history",
        "arena_admin_dashboard_security_events",
        "arena_admin_dashboard_service_status",
        "arena_admin_dashboard_submissions",
        "arena_admin_dashboard_terms",
        "arena_admin_problem_list",
        "arena_admin_user_list",
    }
)
_PROFILE_ID = re.compile(r"/profile/([0-9a-f-]{36})$")


def _build_app(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """Build the profile test app with production's app-level gates and error handlers."""
    gated = partial(
        FastAPI,
        dependencies=[Depends(enforce_arena_authentication), Depends(load_pending_required_announcement)],
    )
    monkeypatch.setattr(profile_tests, "FastAPI", gated)
    app = profile_tests._build_arena_app(session)
    register_error_handlers(app)
    app.state.image_service = ImageProcessingService(
        config=ImageProcessingConfig(avatar_size=16, max_file_size=2 * 1024 * 1024),
        logger=logging.getLogger(__name__),
    )
    # An administrator opening a profile renders the admin sidebar; stub whichever
    # of its targets the profile app does not already carry.
    existing = {getattr(route, "name", None) for route in app.routes}
    for name in sorted(_ADMIN_NAV - existing):
        app.add_api_route(f"/__stub/{name}", _stub, name=name)
    return app


async def _stub() -> Response:
    return Response("stub")


async def _get(app: FastAPI, path: str, user: ArenaUser | None, headers: dict[str, str] = _JSON) -> Any:
    """GET ``path`` as ``user`` (or a guest) without following redirects."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        if user is not None:
            client.cookies.set("arena_access_token", profile_tests._login_token(app, user))
        return await client.get(path, headers=headers, follow_redirects=False)


async def _viewer(session: AsyncSession, **overrides: object) -> ArenaUser:
    """Persist a viewer account (a visible adult unless overridden)."""
    user = new_user(**overrides)
    user.dta_ativacao_conta = datetime(2026, 1, 1, tzinfo=UTC)
    session.add(user)
    await session.commit()
    return user


def _holder_ids(payload: dict[str, Any]) -> list[str]:
    ids = []
    for holder in payload["holders"]:
        match = _PROFILE_ID.search(holder["profile_url"])
        assert match is not None
        ids.append(match.group(1))
    return ids


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [_HOLDERS, "/badges/not-a-badge/holders.json"])
async def test_guest_gets_401(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    app = _build_app(session, monkeypatch)

    response = await _get(app, path, None)

    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"ativo": False},
        {"email_confirmado": False},
        {"dta_nascimento": None},
        {"dta_nascimento": utc_today() - relativedelta(years=10)},
        {"dta_nascimento": utc_today() - relativedelta(years=15), "consentimento_responsavel": False},
    ],
    ids=["inactive", "unconfirmed-email", "unknown-birth-date", "under-13", "minor-without-consent"],
)
@pytest.mark.parametrize("path", [_HOLDERS, "/badges/not-a-badge/holders.json"])
async def test_account_gates_refuse_before_badge_lookup(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object], path: str
) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session, **overrides)

    response = await _get(app, path, viewer)

    # Logged out (the gate's redirect, whatever the Accept header), never a 404
    # that would reveal the badge lookup ran. The modal script treats a
    # redirected fetch like a 401.
    assert response.status_code == 303
    assert urlparse(response.headers["location"]).path == "/auth/login"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["not-a-badge", "missing_badge"])
async def test_unknown_badge_is_404(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session)

    response = await _get(app, f"/badges/{key}/holders.json", viewer)

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_payload_has_metadata_and_only_visible_holders(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session)
    matrix = visibility_matrix()
    await award(session, list(matrix.values()), await anchor_submission(session))

    response = await _get(app, _HOLDERS, viewer)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    payload = response.json()
    assert set(payload) == {"badge", "share_label", "holders"}
    assert payload["badge"] == {
        "label": "Hello, World!",
        "description": "Solve at least one problem",
        "image_url": "http://testserver/static/img/badges/helloworld.png",
    }
    assert set(_holder_ids(payload)) == {matrix[label].id for label in VISIBLE_CASES}
    by_id = {user.id: user for user in matrix.values()}
    for holder, user_id in zip(payload["holders"], _holder_ids(payload), strict=True):
        user = by_id[user_id]
        assert set(holder) == {"name", "profile_url", "avatar_url"}
        assert holder["name"] == user.username
        assert holder["avatar_url"] == f"http://testserver/user/{user.id}/avatar?v={user.avatar_revision}"
    # Nothing of a hidden holder, and no legal name, reaches the response.
    for label, user in matrix.items():
        if label not in VISIBLE_CASES:
            assert user.id not in response.text
            assert user.username not in response.text
        assert user.nome not in response.text


@pytest.mark.asyncio
async def test_no_visible_holders_is_an_empty_list(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session)
    [hidden] = await award(session, [new_user(public_profile=False)], await anchor_submission(session))

    unheld = await _get(app, "/badges/oneshot/holders.json", viewer)
    only_hidden = await _get(app, _HOLDERS, viewer)

    assert unheld.json()["holders"] == []
    assert unheld.json()["badge"]["label"] == "One Shot"
    assert only_hidden.json()["holders"] == []
    assert hidden.id not in only_hidden.text


@pytest.mark.asyncio
async def test_admin_gets_hidden_holders(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_app(session, monkeypatch)
    admin = await _viewer(session, role=ArenaRole.ARENA_ADMIN)
    matrix = visibility_matrix()
    await award(session, list(matrix.values()), await anchor_submission(session))

    response = await _get(app, _HOLDERS, admin)

    assert set(_holder_ids(response.json())) == {user.id for user in matrix.values()}
    assert all(user.nome not in response.text for user in matrix.values())


@pytest.mark.asyncio
async def test_avatar_url_serves_upload_or_fallback(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session)
    with_photo = new_user()
    with_photo.apply_processed_photo(foto_base64=_PNG, avatar_base64=_PNG, mime_type="image/png")
    without_photo = new_user()
    await award(session, [with_photo, without_photo], await anchor_submission(session))

    payload = (await _get(app, _HOLDERS, viewer)).json()

    urls = {
        user_id: holder["avatar_url"] for holder, user_id in zip(payload["holders"], _holder_ids(payload), strict=True)
    }
    for user in (with_photo, without_photo):
        image = await _get(app, urls[user.id], viewer, headers=_BROWSER)
        assert image.status_code == 200
        assert (image.content, image.headers["content-type"].split(";")[0]) == user.avatar
    assert with_photo.avatar[1] == "image/png"
    assert without_photo.avatar[1] == "image/svg+xml"


@pytest.mark.asyncio
async def test_each_request_draws_again(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session)
    users = await award(session, [new_user() for _ in range(4)], await anchor_submission(session))
    by_id = sorted(user.id for user in users)
    orders = iter([arena_users.c.id.asc(), arena_users.c.id.desc()])
    monkeypatch.setattr(badge_holders_service, "_random_order", lambda: next(orders))

    first = await _get(app, _HOLDERS, viewer)
    second = await _get(app, _HOLDERS, viewer)

    assert _holder_ids(first.json()) == by_id
    assert _holder_ids(second.json()) == list(reversed(by_id))


@pytest.mark.asyncio
async def test_revoked_profile_disappears_and_its_link_is_revalidated(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session)
    admin = await _viewer(session, role=ArenaRole.ARENA_ADMIN)
    [holder] = await award(session, [new_user()], await anchor_submission(session))

    shown = await _get(app, _HOLDERS, viewer)
    holder.public_profile = False
    await session.commit()
    after = await _get(app, _HOLDERS, viewer)

    assert _holder_ids(shown.json()) == [holder.id]
    assert _holder_ids(after.json()) == []
    # A link already shown is re-checked by the profile route itself.
    assert (await _get(app, f"/profile/{holder.id}", viewer, headers=_BROWSER)).status_code == 404
    assert (await _get(app, f"/profile/{holder.id}", admin, headers=_BROWSER)).status_code == 200


@pytest.mark.asyncio
async def test_share_is_the_same_for_every_viewer(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session)
    admin = await _viewer(session, role=ArenaRole.ARENA_ADMIN)
    # Active accounts: viewer, admin, anchor owner, and the two holders = 5.
    await award(session, [new_user(), new_user(public_profile=False)], await anchor_submission(session))

    for user in (viewer, admin):
        assert (await _get(app, _HOLDERS, user)).json()["share_label"] == "40.0%"


def _assert_badge_triggers(html: str) -> None:
    """Earned badges open the shared modal; locked badges trigger nothing."""
    assert html.count('data-badge-holders-url="http://testserver/badges/helloworld/holders.json"') == 1
    assert "/badges/oneshot/holders.json" not in html
    assert html.count('id="arena-badge-holders-modal"') == 1
    assert 'data-bs-target="#arena-badge-holders-modal"' in html
    assert "arena-badge-holders.js" in html


@pytest.mark.asyncio
async def test_public_and_owner_profiles_open_the_modal(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_app(session, monkeypatch)
    viewer = await _viewer(session)
    [owner] = await award(session, [new_user()], await anchor_submission(session))

    public = await _get(app, f"/profile/{owner.id}", viewer, headers=_BROWSER)
    own = await _get(app, "/user/profile?tab=badges", owner, headers=_BROWSER)

    for page in (public, own):
        assert page.status_code == 200
        _assert_badge_triggers(page.text)
    assert "View problem" in public.text
    assert "View awarding submission" in own.text


@pytest.mark.asyncio
async def test_admin_profile_opens_the_modal(session: AsyncSession) -> None:
    app = _build_admin_app(session)
    admin = await _viewer(session, role=ArenaRole.ARENA_ADMIN)
    [target] = await award(session, [new_user()], await anchor_submission(session))
    request = _make_request(app, f"/admin/users/{target.id}", query="tab=badges")

    response = await admin_user_profile(request, target.id, lambda *_: None, tab="badges", admin=admin, session=session)

    html = response.body.decode()
    _assert_badge_triggers(html)
    assert "View awarding submission" in html
