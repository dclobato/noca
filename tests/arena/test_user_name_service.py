#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Name validation and the name-source transitions of ``user_name_service`` (issue #281)."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_user_google_identity import ArenaUserGoogleIdentity
from arena.models.arena_users import ArenaUser
from arena.services import google_identity_service, google_signup_service, user_name_service
from arena.services.google_oauth_service import GoogleIdentityClaims
from tests.arena.test_arena_google_login import GOOGLE_EMAIL, GOOGLE_SUB, create_arena_user, link_google

_MANUAL = "Existing User"
_GOOGLE = "Google Person"


async def _linked(
    session: AsyncSession, *, google_name: str | None = _GOOGLE
) -> tuple[ArenaUser, ArenaUserGoogleIdentity]:
    """Create a user named ``_MANUAL`` with a linked identity carrying ``google_name``."""
    user = await create_arena_user(session)
    identity = await link_google(session, user)
    identity.google_name = google_name
    await session.flush()
    return user, identity


def _claims(name: str | None, email: str | None = GOOGLE_EMAIL) -> GoogleIdentityClaims:
    return GoogleIdentityClaims(sub=GOOGLE_SUB, email=email, email_verified=True, name=name, picture=None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("  Ada Lovelace  ", "Ada Lovelace"),
        ("x" * 120, "x" * 120),
        (" " + "x" * 120 + " ", "x" * 120),
        ("x" * 121, None),
        ("", None),
        ("   ", None),
        (None, None),
        (42, None),
    ],
)
def test_normalize_name_accepts_120_and_never_truncates(value: object, expected: str | None) -> None:
    assert user_name_service.normalize_name(value) == expected


@pytest.mark.parametrize(
    ("claim", "email", "expected"),
    [
        ("  Ada  ", "ada@test.example", "Ada"),
        ("x" * 121, "ada@test.example", "ada"),
        ("   ", "ada@test.example", "ada"),
        (None, "y" * 150 + "@test.example", "y" * 120),
        (None, "@test.example", "Arena user"),
        (None, None, "Arena user"),
    ],
)
def test_signup_name_falls_back_within_the_column_limit(claim: str | None, email: str | None, expected: str) -> None:
    """A blank or over-long claim never yields a blank or over-long name."""
    assert google_signup_service._display_name(_claims(claim, email)) == expected


@pytest.mark.asyncio
async def test_selecting_google_keeps_the_manual_name_and_is_idempotent(session: AsyncSession) -> None:
    user, identity = await _linked(session)

    assert await user_name_service.select_name_source(session, user_id=user.id, use_google=True) is True
    assert (user.nome, identity.manual_name, identity.use_google_name) == (_GOOGLE, _MANUAL, True)

    assert await user_name_service.select_name_source(session, user_id=user.id, use_google=True) is False
    assert identity.manual_name == _MANUAL, "a repeated selection replaced the backup with the Google name"


@pytest.mark.asyncio
async def test_selecting_arena_restores_the_manual_name_once(session: AsyncSession) -> None:
    user, identity = await _linked(session)
    await user_name_service.select_name_source(session, user_id=user.id, use_google=True)

    assert await user_name_service.select_name_source(session, user_id=user.id, use_google=False) is True
    assert (user.nome, identity.manual_name, identity.use_google_name) == (_MANUAL, None, False)

    assert await user_name_service.select_name_source(session, user_id=user.id, use_google=False) is False
    assert user.nome == _MANUAL


@pytest.mark.asyncio
async def test_google_cannot_be_selected_without_an_identity_or_a_stored_name(session: AsyncSession) -> None:
    unlinked = await create_arena_user(session, email="unlinked@test.example")
    with pytest.raises(user_name_service.NameSourceUnavailableError) as not_linked:
        await user_name_service.select_name_source(session, user_id=unlinked.id, use_google=True)
    assert not_linked.value.reason == "not_linked"

    user, identity = await _linked(session, google_name=None)
    with pytest.raises(user_name_service.NameSourceUnavailableError) as no_name:
        await user_name_service.select_name_source(session, user_id=user.id, use_google=True)
    assert no_name.value.reason == "no_google_name"
    assert (user.nome, identity.use_google_name, identity.manual_name) == (_MANUAL, False, None)


@pytest.mark.asyncio
async def test_a_claim_is_stored_but_only_followed_when_google_is_selected(session: AsyncSession) -> None:
    user, identity = await _linked(session, google_name=None)

    assert (
        await user_name_service.record_google_name_claim(
            session, user_id=user.id, identity_id=identity.id, claim="  New Google  "
        )
        is False
    )
    assert (identity.google_name, user.nome) == ("New Google", _MANUAL)

    await user_name_service.select_name_source(session, user_id=user.id, use_google=True)
    assert (
        await user_name_service.record_google_name_claim(
            session, user_id=user.id, identity_id=identity.id, claim="Renamed"
        )
        is True
    )
    assert (identity.google_name, user.nome, identity.manual_name) == ("Renamed", "Renamed", _MANUAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", [None, "", "   ", "x" * 121, 7])
async def test_an_unusable_claim_changes_nothing_and_sync_resumes_later(session: AsyncSession, claim: object) -> None:
    user, identity = await _linked(session)
    await user_name_service.select_name_source(session, user_id=user.id, use_google=True)

    assert (
        await user_name_service.record_google_name_claim(session, user_id=user.id, identity_id=identity.id, claim=claim)
        is False
    )
    assert (user.nome, identity.google_name, identity.manual_name, identity.use_google_name) == (
        _GOOGLE,
        _GOOGLE,
        _MANUAL,
        True,
    )

    assert (
        await user_name_service.record_google_name_claim(
            session, user_id=user.id, identity_id=identity.id, claim="Back Again"
        )
        is True
    )
    assert user.nome == "Back Again"


@pytest.mark.asyncio
async def test_a_claim_for_another_identity_is_ignored(session: AsyncSession) -> None:
    """A login that resolved an identity since replaced must not rename the account."""
    user, identity = await _linked(session)
    await user_name_service.select_name_source(session, user_id=user.id, use_google=True)

    changed = await user_name_service.record_google_name_claim(
        session, user_id=user.id, identity_id="some-earlier-identity", claim="Old Subject"
    )

    assert changed is False
    assert (user.nome, identity.google_name, identity.manual_name) == (_GOOGLE, _GOOGLE, _MANUAL)


@pytest.mark.asyncio
async def test_a_manual_edit_ends_the_sync_and_drops_the_old_backup(session: AsyncSession) -> None:
    user, identity = await _linked(session)
    await user_name_service.select_name_source(session, user_id=user.id, use_google=True)

    assert await user_name_service.set_manual_name(session, user_id=user.id, name="  Typed Now ") == "Typed Now"
    assert (user.nome, identity.use_google_name, identity.manual_name) == ("Typed Now", False, None)

    assert await user_name_service.select_name_source(session, user_id=user.id, use_google=False) is False
    await google_identity_service.unlink_identity(session, identity)
    assert user.nome == "Typed Now", "the pre-edit backup came back"


@pytest.mark.asyncio
async def test_an_unchanged_profile_name_keeps_the_source_but_an_admin_rename_does_not(session: AsyncSession) -> None:
    user, identity = await _linked(session)
    await user_name_service.select_name_source(session, user_id=user.id, use_google=True)

    await user_name_service.set_manual_name(session, user_id=user.id, name=_GOOGLE, keep_source_if_unchanged=True)
    assert (identity.use_google_name, identity.manual_name) == (True, _MANUAL)

    await user_name_service.set_manual_name(session, user_id=user.id, name=_GOOGLE)
    assert (user.nome, identity.use_google_name, identity.manual_name) == (_GOOGLE, False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "   ", "x" * 121])
async def test_an_invalid_manual_name_writes_nothing(session: AsyncSession, name: str) -> None:
    user, identity = await _linked(session)
    await user_name_service.select_name_source(session, user_id=user.id, use_google=True)

    with pytest.raises(user_name_service.InvalidNameError):
        await user_name_service.set_manual_name(session, user_id=user.id, name=name)
    assert (user.nome, identity.use_google_name, identity.manual_name) == (_GOOGLE, True, _MANUAL)


@pytest.mark.asyncio
async def test_unlinking_restores_the_manual_name_only_while_google_is_selected(session: AsyncSession) -> None:
    user, identity = await _linked(session)
    await user_name_service.select_name_source(session, user_id=user.id, use_google=True)
    await google_identity_service.unlink_identity(session, identity)
    assert user.nome == _MANUAL
    assert await google_identity_service.get_identity_for_user(session, user.id) is None

    other = await create_arena_user(session, email="other@test.example")
    other_identity = await link_google(session, other, sub="other-sub")
    other_identity.google_name = _GOOGLE
    await google_identity_service.unlink_identity(session, other_identity)
    assert other.nome == _MANUAL


@pytest.mark.asyncio
async def test_linking_stores_a_valid_claim_without_renaming_the_account(session: AsyncSession) -> None:
    user = await create_arena_user(session)
    identity = await google_identity_service.link_identity(session, user_id=user.id, claims=_claims("  Linked  "))
    assert (identity.google_name, identity.use_google_name, identity.manual_name) == ("Linked", False, None)
    assert user.nome == _MANUAL


@pytest.mark.asyncio
async def test_transfer_carries_the_google_name_and_keeps_the_target_name(session: AsyncSession) -> None:
    orphan = await create_arena_user(
        session, email="orphan@test.example", ativo=False, dta_nascimento=None, password=None
    )
    orphan_identity = await link_google(session, orphan)
    orphan_identity.google_name = _GOOGLE
    target = await create_arena_user(session, email="target@test.example")
    await session.flush()

    moved = await google_signup_service.transfer_pending_signup_identity(session, orphan=orphan, user_id=target.id)

    assert (moved.user_id, moved.google_name, moved.use_google_name, moved.manual_name) == (
        target.id,
        _GOOGLE,
        False,
        None,
    )
    assert target.nome == _MANUAL
