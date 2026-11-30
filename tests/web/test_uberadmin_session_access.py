#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""UberAdmin account eligibility across Web auth dependencies and cookie refresh."""

from typing import Annotated
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shared.enumerations import RoleEnum
from shared.services.security_events import list_recent_security_events
from tests.web._auth_refresh_app import build_auth_app, extract_cookie_value
from web.config import settings
from web.dependencies import (
    ContestAdminContext,
    ContestContext,
    get_avatar_viewer,
    get_contest_admin_context,
    get_contest_context,
)
from web.models import Contest, UberAdmin, User
from web.routes.auth import logout
from web.routes.session import router as session_router
from web.services.actor_service import load_enabled_uberadmin
from web.services.authentication_service import AuthAction, AuthenticationService

AUTH_COOKIE = "noca_access_token"


def _add_routes(app: FastAPI) -> None:
    """Expose the authenticating dependencies through small test endpoints."""

    @app.get("/c/{slug}/participant")
    async def participant(ctx: Annotated[ContestContext, Depends(get_contest_context)]) -> dict[str, str]:
        """Report which actor reached the general contest route."""
        return {"actor": ctx.actor.username}

    @app.get("/c/{slug}/admin")
    async def admin(ctx: Annotated[ContestAdminContext, Depends(get_contest_admin_context)]) -> dict[str, str]:
        """Report which actor reached the contest administration route."""
        return {"actor": ctx.actor.username}

    @app.get("/avatar")
    async def avatar(viewer: Annotated[tuple[UberAdmin | User, bool], Depends(get_avatar_viewer)]) -> dict[str, bool]:
        """Report whether avatar access resolved an UberAdmin viewer."""
        return {"is_uberadmin": viewer[1]}


def _refreshable_cookie(auth: AuthenticationService, username: str) -> dict[str, str]:
    """Build an auth cookie already due for rotation."""
    token = auth.jwt_service.create(
        action=AuthAction.WEB_ACCESS,
        sub=username,
        audience=RoleEnum.UBERADMIN.value,
        expires_in=600,
    )
    assert auth.should_refresh_token(auth.jwt_service.validate(token))
    return {"cookie": f"{AUTH_COOKIE}={token}"}


@pytest.fixture(autouse=True)
def _configure_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the default uncapped sliding session and a predictable refresh window."""
    monkeypatch.setattr(settings, "JWT_REFRESH_MAX_SESSION_SECONDS", 0)
    monkeypatch.setattr(settings, "JWT_EXPIRE_SECONDS", 3600)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_default_auth", [False, True], ids=["resolver", "default-auth"])
@pytest.mark.parametrize("path", ["/c/{slug}/participant", "/c/{slug}/admin", "/uberprotected", "/avatar"])
async def test_uberadmin_access_and_refresh_follow_account_status(
    session: AsyncSession,
    uberadmin: UberAdmin,
    running_contest: Contest,
    with_default_auth: bool,
    path: str,
) -> None:
    """Disable access on the next request and restore it for the same valid token."""
    await session.commit()
    app, auth = build_auth_app(session, with_default_auth=with_default_auth)
    _add_routes(app)
    url = path.format(slug=running_contest.login_slug)
    cookie = _refreshable_cookie(auth, uberadmin.username)
    missing_cookie = _refreshable_cookie(auth, "missing-uberadmin")
    expected_redirect = "/login" if path == "/avatar" and not with_default_auth else "/contests"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        enabled = await client.get(url, headers=cookie)
        assert enabled.status_code == 200
        refreshed = extract_cookie_value(enabled, AUTH_COOKIE)
        assert refreshed and cookie["cookie"] != f"{AUTH_COOKIE}={refreshed}"

        uberadmin.is_enabled = False
        await session.commit()
        disabled = await client.get(url, headers=cookie)
        missing = await client.get(url, headers=missing_cookie)
        assert disabled.status_code == missing.status_code == 302
        assert disabled.headers["location"] == missing.headers["location"] == expected_redirect
        assert extract_cookie_value(disabled, AUTH_COOKIE) is None
        assert extract_cookie_value(missing, AUTH_COOKIE) is None

        uberadmin.is_enabled = True
        await session.commit()
        reenabled = await client.get(url, headers=cookie)
        assert reenabled.status_code == 200
        assert extract_cookie_value(reenabled, AUTH_COOKIE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_headers", "status_code", "redirect_header"),
    [({}, 302, "location"), ({"HX-Request": "true"}, 401, "hx-redirect")],
    ids=["browser", "htmx"],
)
async def test_uberadmin_heartbeat_checks_account_before_refresh(
    session: AsyncSession,
    uberadmin: UberAdmin,
    request_headers: dict[str, str],
    status_code: int,
    redirect_header: str,
) -> None:
    """Exercise the global guard through a route with no actor resolver."""
    await session.commit()
    app, auth = build_auth_app(session, with_default_auth=True)
    app.include_router(session_router)
    headers = {**request_headers, **_refreshable_cookie(auth, uberadmin.username)}
    missing_headers = {**request_headers, **_refreshable_cookie(auth, "missing-uberadmin")}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        enabled = await client.post("/session/heartbeat", headers=headers)
        assert enabled.status_code == 200
        assert extract_cookie_value(enabled, AUTH_COOKIE)

        uberadmin.is_enabled = False
        await session.commit()
        for refused_headers in (headers, missing_headers):
            refused = await client.post("/session/heartbeat", headers=refused_headers)
            assert refused.status_code == status_code
            assert refused.headers[redirect_header] == "/contests"
            assert extract_cookie_value(refused, AUTH_COOKIE) is None


@pytest.mark.asyncio
async def test_disabled_uberadmin_logout_clears_cookie_and_records_actor(
    session: AsyncSession,
    uberadmin: UberAdmin,
) -> None:
    """Preserve cleanup and audit identity on explicit logout."""
    uberadmin.is_enabled = False
    await session.commit()
    app, auth = build_auth_app(session, with_default_auth=True)
    app.add_api_route("/logout", logout, methods=["POST"])
    cookie = _refreshable_cookie(auth, uberadmin.username)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        signed_out = await client.post("/logout", headers=cookie)
        assert signed_out.status_code == 303
        assert extract_cookie_value(signed_out, AUTH_COOKIE) == ""

    (event,) = await list_recent_security_events(session, module="web", event_type="auth_logout")
    assert event.actor_user_id == uberadmin.id
    assert event.actor_label == uberadmin.username


@pytest.mark.asyncio
async def test_uberadmin_cache_reuses_only_the_same_session_and_username(
    session: AsyncSession,
    engine: AsyncEngine,
    uberadmin: UberAdmin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reuse the positive result for its lookup key and query for other keys."""
    await session.commit()
    scalar = AsyncMock(wraps=session.scalar)
    monkeypatch.setattr(session, "scalar", scalar)
    request = Request({"type": "http"})

    assert await load_enabled_uberadmin(request, session, uberadmin.username) is uberadmin
    assert await load_enabled_uberadmin(request, session, uberadmin.username) is uberadmin
    scalar.assert_awaited_once()

    assert await load_enabled_uberadmin(request, session, "missing-uberadmin") is None
    assert scalar.await_count == 2

    async with AsyncSession(engine) as other_session:
        loaded = await load_enabled_uberadmin(request, other_session, uberadmin.username)
        assert loaded is not None and loaded is not uberadmin
        assert loaded.id == uberadmin.id


@pytest.mark.asyncio
@pytest.mark.parametrize("initially_disabled", [True, False], ids=["disabled", "missing"])
async def test_ineligible_uberadmin_result_is_not_cached(
    session: AsyncSession,
    uberadmin: UberAdmin,
    initially_disabled: bool,
) -> None:
    """Read the account again after a disabled or missing lookup."""
    username = uberadmin.username if initially_disabled else "new-uberadmin-username"
    uberadmin.is_enabled = not initially_disabled
    await session.flush()
    request = Request({"type": "http"})
    assert await load_enabled_uberadmin(request, session, username) is None

    uberadmin.username = username
    uberadmin.is_enabled = True
    await session.flush()
    assert await load_enabled_uberadmin(request, session, username) is uberadmin
