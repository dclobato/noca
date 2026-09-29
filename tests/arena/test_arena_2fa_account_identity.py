#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The 2FA page names the account being authenticated and offers a way out.

A Google identity joins on Google's subject, not on the email, so the Google
account that reached the 2FA step can carry a different address from the Arena
account. The page shows both, and "Not you?" abandons the pending login and makes
the next Google sign-in show Google's account chooser.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_auth_service import set_pending_2fa_token
from tests.arena.test_arena_google_login import (
    GOOGLE_EMAIL,
    StubGoogleClient,
    build_google_app,
    create_arena_user,
    link_google,
)

ARENA_EMAIL = "arena-account@test.example"


def _plant_token_route(app: FastAPI, token: str) -> None:
    """Add a stub that writes *token* into the session as the pending-2FA token."""

    @app.post("/test-plant-2fa-token")
    async def _plant(request: Request) -> Response:
        request.session["pending_2fa_token"] = token
        return Response("ok")


@pytest.mark.asyncio
async def test_2fa_page_without_pending_token_redirects_to_login(session: AsyncSession) -> None:
    """A form that could only fail on submit is not rendered at all."""
    app = build_google_app(session, enabled=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/auth/2fa", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith("/auth/login")


@pytest.mark.asyncio
async def test_2fa_page_with_invalid_pending_token_redirects_to_login(session: AsyncSession) -> None:
    """An unreadable token is dropped and the visitor starts over."""
    app = build_google_app(session, enabled=False)
    _plant_token_route(app, "not-a-jwt")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/test-plant-2fa-token")
        response = await client.get("/auth/2fa", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith("/auth/login")


@pytest.mark.asyncio
async def test_2fa_page_names_the_account_after_a_password_login(session: AsyncSession) -> None:
    """A password login shows the Arena account and no Google account."""
    app = build_google_app(session, enabled=False)
    user = await create_arena_user(session, email=ARENA_EMAIL, usa_2fa=True)
    await session.commit()
    _plant_token_route(app, set_pending_2fa_token(user, app.state.jwt_service))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/test-plant-2fa-token")
        response = await client.get("/auth/2fa")

    assert response.status_code == 200
    assert "Signing in as" in response.text
    assert user.nome in response.text
    assert ARENA_EMAIL in response.text
    assert "via Google account" not in response.text
    assert "Not you?" in response.text


@pytest.mark.asyncio
async def test_2fa_page_names_both_accounts_after_a_google_login(session: AsyncSession) -> None:
    """A Google login shows the Arena account and the Google account that reached it."""
    app = build_google_app(session)
    stub: StubGoogleClient = app.state.google_oauth
    stub.set_claims()
    user = await create_arena_user(session, email=ARENA_EMAIL, usa_2fa=True)
    await link_google(session, user)
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.get("/auth/google/callback", follow_redirects=False)
        response = await client.get("/auth/2fa")

    assert response.status_code == 200
    assert ARENA_EMAIL in response.text
    assert "via Google account" in response.text
    assert GOOGLE_EMAIL in response.text


@pytest.mark.asyncio
async def test_not_you_drops_the_pending_login(session: AsyncSession) -> None:
    """After "Not you?" the pending login is gone and cannot be resumed."""
    app = build_google_app(session)
    stub: StubGoogleClient = app.state.google_oauth
    stub.set_claims()
    user = await create_arena_user(session, email=ARENA_EMAIL, usa_2fa=True)
    await link_google(session, user)
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.get("/auth/google/callback", follow_redirects=False)
        cancel = await client.post("/auth/2fa/cancel", follow_redirects=False)
        page = await client.get("/auth/2fa", follow_redirects=False)

    assert cancel.status_code == 303
    assert cancel.headers["location"].endswith("/auth/login")
    assert page.status_code == 303, "the abandoned pending login must not be resumable"
