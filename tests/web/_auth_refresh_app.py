#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""ASGI harness for Web authentication and sliding-cookie tests."""

import logging
from http.cookies import SimpleCookie
from typing import Annotated, cast

from fastapi import Depends, FastAPI, Request
from fastapi_flash import FlashService
from httpx import Response
from jwtservice import JWTService, load_token_config_from_dict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from shared.services.geolocation import GeolocationDetails, GeolocationIP
from web.dependencies import enforce_web_default_auth, get_request_user, get_uberadmin
from web.middleware.auth_token_refresh import AuthTokenRefreshMiddleware
from web.models.users import UberAdmin, User
from web.services.authentication_service import AuthAction, AuthenticationService

TEST_JWT_SECRET = "test-secret-key-for-tests-only-32bytes"


class _NoopGeo:
    """Geolocation stand-in for authentication tests."""

    def get_details_by_ip(self, ip_address: str | None) -> GeolocationDetails | None:
        """Skip geolocation for the test client."""
        return None


def build_auth_app(session: AsyncSession, *, with_default_auth: bool = False) -> tuple[FastAPI, AuthenticationService]:
    """Build the refresh test harness, optionally with app-wide authentication."""
    dependencies = [Depends(enforce_web_default_auth)] if with_default_auth else []
    app = FastAPI(dependencies=dependencies)
    app.add_middleware(SessionMiddleware, secret_key="test-secret-key")
    app.add_middleware(AuthTokenRefreshMiddleware)

    jwt_service = JWTService(
        config=load_token_config_from_dict(
            {
                "SECRET_KEY": TEST_JWT_SECRET,
                "JWTSERVICE_ALGORITHM": "HS256",
                "JWTSERVICE_ISSUER": "noca-test",
            }
        ),
        logger=logging.getLogger(__name__),
        action_enum=AuthAction,
    )
    auth_service = AuthenticationService(
        jwt_service=jwt_service,
        geolocation_service=cast(GeolocationIP, _NoopGeo()),
        logger=logging.getLogger(__name__),
    )
    app.state.auth_service = auth_service
    app.state.db_session = async_sessionmaker(session.bind, expire_on_commit=False)

    @app.get("/login", name="login_get")
    async def _login(request: Request) -> dict[str, object]:
        """Return any flash messages for the global login page."""
        return {"messages": FlashService(request).get_flashed_messages(with_categories=True)}

    @app.get("/c/{slug}/login", name="contest_login_get")
    async def _contest_login(request: Request, slug: str) -> dict[str, object]:
        """Return the contest and any flash messages for its login page."""
        return {
            "slug": slug,
            "messages": FlashService(request).get_flashed_messages(with_categories=True),
        }

    @app.get("/contests", name="contests_list")
    async def _contests() -> dict[str, str]:
        """Provide the public contest gateway for auth redirects."""
        return {"ok": "ok"}

    @app.get("/protected")
    async def _protected(user: Annotated[User, Depends(get_request_user)]) -> dict[str, str]:
        """Expose the authenticated contest user."""
        return {"username": user.username}

    @app.get("/uberprotected")
    async def _uberprotected(user: Annotated[UberAdmin, Depends(get_uberadmin)]) -> dict[str, str]:
        """Expose the authenticated UberAdmin."""
        return {"username": user.username}

    return app, auth_service


def extract_cookie_value(response: Response, name: str) -> str | None:
    """Return the value of a cookie set by this response, if present."""
    cookie = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        cookie.load(header)
    morsel = cookie.get(name)
    return morsel.value if morsel else None
