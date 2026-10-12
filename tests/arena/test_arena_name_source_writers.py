#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Profile and admin writers of the account name against the Google name source (issue #281)."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings as arena_settings
from arena.models.arena_user_google_identity import ArenaUserGoogleIdentity
from arena.models.arena_users import ArenaUser
from shared.enumerations import ArenaRole
from tests.arena.test_admin_users import _TEST_PASSWORD, _build_admin_app
from tests.arena.test_admin_users import _create_arena_user as _create_admin_side_user
from tests.arena.test_admin_users import _login_token as _admin_login_token
from tests.arena.test_arena_google_login import link_google
from tests.arena.test_arena_user_profile_routes import (
    _build_arena_app,
    _create_arena_user,
    _login_token,
    _personal_data_payload,
)

_MANUAL = "Profile User"
_GOOGLE = "Google Person"


async def _follow_google(session: AsyncSession, user: ArenaUser, *, google_name: str = _GOOGLE) -> None:
    """Link a Google identity and commit the user as following its name."""
    identity = await link_google(session, user)
    identity.google_name, identity.use_google_name, identity.manual_name = google_name, True, user.nome
    user.nome = google_name
    await session.commit()


async def _state(session: AsyncSession, user: ArenaUser) -> tuple[str, bool, str | None]:
    """Return the committed (nome, use_google_name, manual_name)."""
    nome = await session.scalar(select(ArenaUser.nome).where(ArenaUser.id == user.id))
    identity = (
        await session.execute(
            select(ArenaUserGoogleIdentity)
            .where(ArenaUserGoogleIdentity.user_id == user.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return str(nome), identity.use_google_name, identity.manual_name


async def _save_profile(session: AsyncSession, user: ArenaUser, payload: dict[str, object]) -> Response:
    app = _build_arena_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", _login_token(app, user))
        return await client.post("/user/profile/personal-data", json=payload)


def _payload(**overrides: object) -> dict[str, object]:
    """Return a valid payload without ``name``, as the form sends it while Google is the source."""
    payload = _personal_data_payload()
    del payload["name"]
    return payload | overrides


@pytest.mark.asyncio
async def test_saving_another_field_without_a_name_keeps_the_google_source(session: AsyncSession) -> None:
    user = await _create_arena_user(session)
    await _follow_google(session, user)

    response = await _save_profile(session, user, _payload(prefered_language="pt-BR"))

    assert response.status_code == 200
    assert response.json()["name"] == _GOOGLE
    assert response.json()["prefered_language"] == "pt-BR"
    assert await _state(session, user) == (_GOOGLE, True, _MANUAL)


@pytest.mark.asyncio
async def test_an_unchanged_name_in_the_payload_keeps_the_google_source(session: AsyncSession) -> None:
    user = await _create_arena_user(session)
    await _follow_google(session, user)

    response = await _save_profile(session, user, _payload(name=f"  {_GOOGLE} "))

    assert response.status_code == 200
    assert await _state(session, user) == (_GOOGLE, True, _MANUAL)


@pytest.mark.asyncio
async def test_a_typed_profile_name_ends_the_sync_and_drops_the_backup(session: AsyncSession) -> None:
    user = await _create_arena_user(session)
    await _follow_google(session, user)

    response = await _save_profile(session, user, _payload(name="  Typed Now "))

    assert response.status_code == 200
    assert response.json()["name"] == "Typed Now"
    assert await _state(session, user) == ("Typed Now", False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "status"),
    [
        ({"language_id": "no-such-language"}, 400),
        ({"country_code": "ZZ"}, 400),
        ({"affiliation_id": "no-such-affiliation"}, 400),
        ({"date_of_birth": "not-a-date"}, 422),
        ({"date_of_birth": "2015-01-01", "public_profile": True}, 400),
    ],
)
async def test_a_request_refused_for_another_field_leaves_name_and_source_alone(
    session: AsyncSession, overrides: dict[str, object], status: int
) -> None:
    user = await _create_arena_user(session)
    await _follow_google(session, user)

    response = await _save_profile(session, user, _payload(name="Typed Now") | overrides)

    assert response.status_code == status
    assert await _state(session, user) == (_GOOGLE, True, _MANUAL)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "status"), [("x" * 120, 200), ("x" * 121, 422), ("   ", 422)])
async def test_profile_name_limit_is_120_characters(session: AsyncSession, name: str, status: int) -> None:
    user = await _create_arena_user(session)

    response = await _save_profile(session, user, _payload(name=name))

    assert response.status_code == status
    expected = name if status == 200 else _MANUAL
    assert await session.scalar(select(ArenaUser.nome).where(ArenaUser.id == user.id)) == expected


@pytest.mark.asyncio
async def test_profile_disables_the_name_field_while_it_follows_google(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arena_settings, "GOOGLE_OAUTH_ENABLED", True)
    user = await _create_arena_user(session)
    await _follow_google(session, user)
    app = _build_arena_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", _login_token(app, user))
        response = await client.get("/user/profile")

    name_input = response.text.split('id="profile-name-input"', 1)[1].split(">", 1)[0]
    assert "disabled" in name_input
    assert 'aria-describedby="profile-name-source-help"' in name_input
    assert 'id="profile-name-source-help"' in response.text


@pytest.mark.asyncio
async def test_profile_keeps_the_name_field_editable_for_an_arena_sourced_name(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arena_settings, "GOOGLE_OAUTH_ENABLED", True)
    user = await _create_arena_user(session)
    identity = await link_google(session, user)
    identity.google_name = _GOOGLE
    await session.commit()
    app = _build_arena_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", _login_token(app, user))
        response = await client.get("/user/profile")

    name_input = response.text.split('id="profile-name-input"', 1)[1].split(">", 1)[0]
    assert "disabled" not in name_input
    assert 'id="profile-name-source-help"' not in response.text


@pytest.mark.asyncio
async def test_linked_accounts_tab_offers_the_name_source_with_escaped_names(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arena_settings, "GOOGLE_OAUTH_ENABLED", True)
    user = await _create_arena_user(session)
    await _follow_google(session, user, google_name="<b>Bold</b> & Co")
    app = _build_arena_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", _login_token(app, user))
        response = await client.get("/user/profile?tab=linked-accounts")

    assert response.status_code == 200
    assert 'id="profile-name-source-heading"' in response.text
    assert "/auth/google/name-source" in response.text
    assert "&lt;b&gt;Bold&lt;/b&gt; &amp; Co" in response.text
    assert "<b>Bold</b>" not in response.text
    assert _MANUAL in response.text, "the kept manual name is shown beside the Arena option"


@pytest.mark.asyncio
async def test_linked_accounts_tab_disables_google_until_a_name_is_stored(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arena_settings, "GOOGLE_OAUTH_ENABLED", True)
    user = await _create_arena_user(session)
    await link_google(session, user)
    await session.commit()
    app = _build_arena_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", _login_token(app, user))
        response = await client.get("/user/profile?tab=linked-accounts")

    name_form = response.text.split('id="profile-name-source-heading"', 1)[1]
    google_radio = name_form.split('value="google"', 1)[1].split(">", 1)[0]
    assert "disabled" in google_radio
    assert 'id="name-source-unavailable"' in name_form


async def _admin_and_following_target(session: AsyncSession) -> tuple[ArenaUser, ArenaUser]:
    admin = await _create_admin_side_user(session, name="Admin", email="admin@test.example", role=ArenaRole.ARENA_ADMIN)
    target = await _create_admin_side_user(session, name=_MANUAL, email="target@test.example")
    await _follow_google(session, target)
    return admin, target


async def _admin_post(session: AsyncSession, admin: ArenaUser, path: str, data: dict[str, str]) -> Response:
    app = _build_admin_app(session)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _admin_login_token(app, admin)},
    ) as client:
        return await client.post(path, data=data, follow_redirects=False)


@pytest.mark.asyncio
async def test_admin_rename_ends_the_sync_and_drops_the_backup(session: AsyncSession) -> None:
    admin, target = await _admin_and_following_target(session)

    response = await _admin_post(session, admin, f"/admin/users/{target.id}/change-name", {"new_name": " Corrected "})

    assert response.status_code == 303
    assert await _state(session, target) == ("Corrected", False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_name", ["x" * 121, "   "])
async def test_admin_rename_refuses_an_invalid_name_without_touching_the_source(
    session: AsyncSession, new_name: str
) -> None:
    admin, target = await _admin_and_following_target(session)

    response = await _admin_post(session, admin, f"/admin/users/{target.id}/change-name", {"new_name": new_name})

    assert response.status_code == 303
    assert await _state(session, target) == (_GOOGLE, True, _MANUAL)


@pytest.mark.asyncio
async def test_admin_unlink_restores_the_manual_name(session: AsyncSession) -> None:
    admin, target = await _admin_and_following_target(session)

    response = await _admin_post(
        session, admin, f"/admin/users/{target.id}/unlink-google", {"confirm_password": _TEST_PASSWORD}
    )

    assert response.status_code == 303
    assert await session.scalar(select(ArenaUser.nome).where(ArenaUser.id == target.id)) == _MANUAL
    assert await session.scalar(select(ArenaUserGoogleIdentity.id)) is None
