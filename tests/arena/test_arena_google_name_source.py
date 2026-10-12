#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Google routes that choose, synchronize and restore the account name (issue #281)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_user_google_identity import ArenaUserGoogleIdentity
from arena.models.arena_users import ArenaUser
from arena.services import google_identity_service
from tests.arena.test_arena_google_login import (
    GOOGLE_EMAIL,
    GOOGLE_SUB,
    StubGoogleClient,
    build_google_app,
    create_arena_user,
    ensure_affiliation,
    google_enabled,  # noqa: F401 - fixture re-exported for use in this module
    link_google,
    login_token,
    processed_google_avatar,
)

_MANUAL = "Existing User"
_GOOGLE = "Google Person"


async def _linked(
    session: AsyncSession, *, google_name: str | None = _GOOGLE, following: bool = False, usa_2fa: bool = False
) -> tuple[ArenaUser, ArenaUserGoogleIdentity]:
    """Commit a linked user, optionally already following its Google name."""
    user = await create_arena_user(session, usa_2fa=usa_2fa)
    identity = await link_google(session, user)
    identity.google_name = google_name
    if following:
        identity.use_google_name = True
        identity.manual_name = user.nome
        user.nome = google_name or ""
    await session.commit()
    return user, identity


async def _post_source(app: FastAPI, user: ArenaUser, source: str) -> Response:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", login_token(app, user))
        return await client.post("/auth/google/name-source", data={"source": source}, follow_redirects=False)


async def _callback(app: FastAPI, **claims: object) -> Response:
    stub: StubGoogleClient = app.state.google_oauth
    stub.set_claims(**claims)  # type: ignore[arg-type]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.get("/auth/google/callback", follow_redirects=False)


async def _state(session: AsyncSession, user: ArenaUser) -> tuple[str, str | None, bool, str | None]:
    """Return the committed (nome, google_name, use_google_name, manual_name)."""
    nome = await session.scalar(select(ArenaUser.nome).where(ArenaUser.id == user.id))
    identity = (
        await session.execute(
            select(ArenaUserGoogleIdentity)
            .where(ArenaUserGoogleIdentity.user_id == user.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return str(nome), identity.google_name, identity.use_google_name, identity.manual_name


@pytest.mark.asyncio
async def test_name_source_route_switches_to_google_and_back(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
) -> None:
    app = build_google_app(session)
    user, _identity = await _linked(session)

    response = await _post_source(app, user, "google")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/user/profile?tab=linked-accounts")
    assert await _state(session, user) == (_GOOGLE, _GOOGLE, True, _MANUAL)

    await _post_source(app, user, "google")
    assert await _state(session, user) == (_GOOGLE, _GOOGLE, True, _MANUAL)

    await _post_source(app, user, "arena")
    assert await _state(session, user) == (_MANUAL, _GOOGLE, False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["facebook", ""])
async def test_name_source_route_refuses_an_unknown_source(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
    source: str,
) -> None:
    app = build_google_app(session)
    user, _identity = await _linked(session)

    response = await _post_source(app, user, source)

    assert response.status_code in (303, 422)
    assert await _state(session, user) == (_MANUAL, _GOOGLE, False, None)


@pytest.mark.asyncio
async def test_name_source_route_refuses_google_without_a_stored_name_or_an_identity(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
) -> None:
    app = build_google_app(session)
    user, _identity = await _linked(session, google_name=None)
    unlinked = await create_arena_user(session, email="unlinked@test.example")
    await session.commit()

    assert (await _post_source(app, user, "google")).status_code == 303
    assert await _state(session, user) == (_MANUAL, None, False, None)

    assert (await _post_source(app, unlinked, "google")).status_code == 303
    assert await session.scalar(select(ArenaUser.nome).where(ArenaUser.id == unlinked.id)) == _MANUAL


@pytest.mark.asyncio
async def test_google_login_stores_the_claim_without_renaming_an_arena_sourced_account(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
) -> None:
    app = build_google_app(session)
    user, _identity = await _linked(session, google_name=None)

    response = await _callback(app, name="  Fresh From Google ")

    assert "arena_access_token" in response.cookies
    assert await _state(session, user) == (_MANUAL, "Fresh From Google", False, None)


@pytest.mark.asyncio
async def test_google_login_renames_a_google_sourced_account(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
) -> None:
    app = build_google_app(session)
    user, _identity = await _linked(session, following=True)

    response = await _callback(app, name="Renamed At Google")

    assert "arena_access_token" in response.cookies
    assert await _state(session, user) == ("Renamed At Google", "Renamed At Google", True, _MANUAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", [None, "", "   ", "x" * 121, 7])
async def test_google_login_with_an_unusable_claim_keeps_name_and_choice(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
    claim: object,
) -> None:
    app = build_google_app(session)
    user, _identity = await _linked(session, following=True)

    response = await _callback(app, name=claim)
    assert "arena_access_token" in response.cookies, "an unusable name claim must not block the login"
    assert await _state(session, user) == (_GOOGLE, _GOOGLE, True, _MANUAL)

    await _callback(app, name="Valid Again")
    assert await _state(session, user) == ("Valid Again", "Valid Again", True, _MANUAL)


@pytest.mark.asyncio
async def test_google_login_held_at_the_second_factor_still_keeps_the_synchronized_name(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
) -> None:
    """The 2FA branch returns without committing, so the name commits on its own."""
    app = build_google_app(session)
    user, _identity = await _linked(session, following=True, usa_2fa=True)

    response = await _callback(app, name="Renamed At Google")

    assert response.headers["location"].endswith("/auth/2fa")
    assert "arena_access_token" not in response.cookies
    assert await _state(session, user) == ("Renamed At Google", "Renamed At Google", True, _MANUAL)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claim", "expected_nome", "expected_google_name"),
    [
        ("  Google Person  ", "Google Person", "Google Person"),
        ("x" * 120, "x" * 120, "x" * 120),
        ("x" * 121, "gmail-user", None),
        ("   ", "gmail-user", None),
        (None, "gmail-user", None),
    ],
)
async def test_google_first_signup_seeds_a_valid_name(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
    claim: str | None,
    expected_nome: str,
    expected_google_name: str | None,
) -> None:
    """An unusable claim falls back to the local part of ``GOOGLE_EMAIL``."""
    assert GOOGLE_EMAIL.split("@", 1)[0] == "gmail-user"
    app = build_google_app(session)
    await ensure_affiliation(session)
    await session.commit()

    response = await _callback(app, name=claim)

    assert response.headers["location"].endswith("/auth/google/complete")
    created = (await session.execute(select(ArenaUser).where(ArenaUser.email_normalizado == GOOGLE_EMAIL))).scalar_one()
    identity = (
        await session.execute(select(ArenaUserGoogleIdentity).where(ArenaUserGoogleIdentity.google_sub == GOOGLE_SUB))
    ).scalar_one()
    assert created.nome == expected_nome
    assert (identity.google_name, identity.use_google_name, identity.manual_name) == (expected_google_name, False, None)


@pytest.mark.asyncio
async def test_self_service_unlink_restores_the_manual_name(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
) -> None:
    app = build_google_app(session)
    user, _identity = await _linked(session, following=True)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", login_token(app, user))
        response = await client.post("/auth/google/unlink", follow_redirects=False)

    assert response.status_code == 303
    assert await session.scalar(select(ArenaUser.nome).where(ArenaUser.id == user.id)) == _MANUAL
    assert await session.scalar(select(ArenaUserGoogleIdentity.id)) is None


@pytest.mark.asyncio
async def test_a_refused_unlink_leaves_the_google_name_in_place(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
) -> None:
    """The last-method guard refuses before anything about the name is touched."""
    app = build_google_app(session)
    user = await create_arena_user(session, password=None)
    identity = await link_google(session, user)
    identity.google_name, identity.use_google_name, identity.manual_name = _GOOGLE, True, user.nome
    user.nome = _GOOGLE
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", login_token(app, user))
        await client.post("/auth/google/unlink", follow_redirects=False)

    assert await _state(session, user) == (_GOOGLE, _GOOGLE, True, _MANUAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["callback", "avatar-source"])
async def test_no_identity_write_precedes_the_account_lock(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """Identity first, account second is the order that deadlocks against a name change."""
    app = build_google_app(session)
    app.state.google_avatar_service.download = AsyncMock(return_value=processed_google_avatar())
    user = await create_arena_user(session)
    await link_google(session, user, picture_url="https://lh3.googleusercontent.com/a/old", use_google_avatar=True)
    await session.commit()

    locked: list[bool] = []
    early_writes: list[str] = []
    real_lock = google_identity_service.lock_linked_identity

    async def recording_lock(*args: Any, **kwargs: Any) -> bool:
        result = await real_lock(*args, **kwargs)
        locked.append(result)
        return result

    def watch(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.lstrip().upper().startswith("UPDATE ARENA_USER_GOOGLE_IDENTITIES") and not locked:
            early_writes.append(statement)

    monkeypatch.setattr(google_identity_service, "lock_linked_identity", recording_lock)
    engine = session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", watch)
    try:
        if route == "callback":
            response = await _callback(app, name="Renamed", picture="https://lh3.googleusercontent.com/a/new")
            assert "arena_access_token" in response.cookies
        else:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
                client.cookies.set("arena_access_token", login_token(app, user))
                response = await client.post(
                    "/auth/google/avatar-source", data={"source": "google"}, follow_redirects=False
                )
            assert response.status_code == 303
    finally:
        event.remove(engine, "before_cursor_execute", watch)

    assert locked == [True]
    assert early_writes == []
    identity = (
        await session.execute(select(ArenaUserGoogleIdentity).execution_options(populate_existing=True))
    ).scalar_one()
    assert identity.google_avatar_base64 == "bmV3", "the downloaded picture was not stored"


@pytest.mark.asyncio
async def test_google_login_is_refused_when_the_identity_was_unlinked_meanwhile(
    session: AsyncSession,
    google_enabled: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An identity that stopped being the linked one before the lock signs nobody in."""
    app = build_google_app(session)
    user, _identity = await _linked(session, following=True)

    async def no_longer_linked(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(google_identity_service, "lock_linked_identity", no_longer_linked)

    response = await _callback(app, name="Renamed At Google")

    assert response.headers["location"].endswith("/auth/login")
    assert "arena_access_token" not in response.cookies
    assert await _state(session, user) == (_GOOGLE, _GOOGLE, True, _MANUAL)
