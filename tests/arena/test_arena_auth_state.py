#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authentication state lives in arena_user_auth_state and fails closed when absent.

Logins, OTP use, session invalidation and the forced-password-change flag must leave
``arena_users.updated_at`` alone, while account changes still move it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime

import pyotp
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models.arena_users  # noqa: F401
from arena.models.arena_user_auth_state import ArenaUserAuthState
from arena.models.arena_user_credentials import MissingAuthStateError
from arena.models.arena_users import ArenaUser
from arena.services import arena_auth_service, user_service
from arena.services.token_service import ArenaTokenAction
from arena.services.user_2fa_service import Autenticacao2FA, validar_codigo_2fa
from arena.services.user_auth_state_service import apply_password_change
from arena.services.user_service import UserOperationStatus
from shared.db_schema.arena import arena_user_auth_state, arena_users
from shared.enumerations import ArenaRole
from tests.arena.test_arena_auth_dependency import _build_full_arena_app
from tests.arena.test_arena_auth_routes import _build_arena_app, _user_by_email
from tests.arena.test_signup_username import _signup, _signup_form

_PINNED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
_PASSWORD = "StrongPass1!"


class _StubSecretsManager:
    """Round-trips EncryptedString without real cryptography, for this module only."""

    def encrypt(self, plaintext: bytes) -> tuple[str, bytes]:
        """Return a version tag and the plaintext unchanged."""
        return "v1", plaintext

    def decrypt(self, ciphertext: bytes, version_hint: str) -> tuple[str, bytes]:
        """Return the version hint and the stored bytes unchanged."""
        return version_hint, ciphertext


@pytest.fixture
def encrypted_columns() -> Iterator[None]:
    """Register a stub SecretsManager so the encrypted TOTP secret can be stored."""
    import shared.db_schema.custom_types as custom_types

    previous = custom_types._secrets_manager
    custom_types.init_encrypted_string(_StubSecretsManager())  # type: ignore[arg-type]
    try:
        yield
    finally:
        custom_types._secrets_manager = previous


async def _make_user(session: AsyncSession, *, usa_2fa: bool = False, with_state: bool = True) -> ArenaUser:
    """Persist a user and pin its updated_at to a known past instant."""
    user = ArenaUser(
        id=str(uuid.uuid4()),
        nome="Auth State User",
        email_normalizado=f"auth-{uuid.uuid4().hex[:8]}@test.example",
        role=ArenaRole.ARENA_USER,
        ativo=True,
        email_confirmado=True,
        dta_nascimento=date(2000, 1, 1),
        consentimento_responsavel=True,
        aceitou_termos_privacidade=True,
        usa_2fa=usa_2fa,
    )
    if with_state:
        user.auth_state = ArenaUserAuthState(session_version=3, precisa_trocar_senha=False)
    user.password = _PASSWORD
    if usa_2fa:
        user.otp_secret = pyotp.random_base32()
    session.add(user)
    await session.flush()
    await session.execute(update(arena_users).where(arena_users.c.id == user.id).values(updated_at=_PINNED))
    await session.commit()
    await session.refresh(user)
    return user


async def _updated_at(session: AsyncSession, user_id: str) -> datetime:
    value = await session.scalar(select(arena_users.c.updated_at).where(arena_users.c.id == user_id))
    assert value is not None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _reload(session: AsyncSession, user_id: str) -> ArenaUser:
    """Reload a user with its relationships, bypassing the identity map."""
    return (
        await session.execute(
            select(ArenaUser).where(ArenaUser.id == user_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _drop_state_row(session: AsyncSession, user_id: str) -> None:
    await session.execute(delete(arena_user_auth_state).where(arena_user_auth_state.c.user_id == user_id))
    await session.commit()
    session.expire_all()


@pytest.mark.asyncio
async def test_login_record_leaves_updated_at_intact(session: AsyncSession) -> None:
    user = await _make_user(session)

    result = await arena_auth_service.registrar_login_concluido(user, session)
    await session.commit()

    assert result.status == UserOperationStatus.SUCCESS
    assert user.ultimo_login is not None
    assert await _updated_at(session, user.id) == _PINNED


@pytest.mark.asyncio
async def test_a_valid_otp_leaves_updated_at_intact(session: AsyncSession, encrypted_columns: None) -> None:
    user = await _make_user(session, usa_2fa=True)
    code = pyotp.TOTP(user.otp_secret).now()

    result = await validar_codigo_2fa(user, code, session)
    await session.commit()

    assert result.success is True
    assert user.ultimo_otp == code
    assert await _updated_at(session, user.id) == _PINNED


@pytest.mark.asyncio
async def test_session_invalidation_and_force_flag_leave_updated_at_intact(session: AsyncSession) -> None:
    user = await _make_user(session)

    await user_service.invalidate_sessions(user, session)
    await user_service.marcar_para_trocar_senha(user, session)
    await session.commit()
    assert (user.session_version, user.precisa_trocar_senha) == (4, True)
    assert user.dta_marcacao_troca_senha is not None
    assert await _updated_at(session, user.id) == _PINNED

    from arena.services import admin_user_service

    await admin_user_service.toggle_force_password_change(user, session)
    await session.commit()
    assert user.precisa_trocar_senha is False
    assert user.dta_marcacao_troca_senha is None
    assert await _updated_at(session, user.id) == _PINNED


@pytest.mark.asyncio
async def test_a_password_change_still_updates_the_account_timestamp(session: AsyncSession) -> None:
    user = await _make_user(session)

    new_version = await apply_password_change(session, user, "AnotherStrong2!")
    await session.commit()

    assert new_version == 4
    assert await _updated_at(session, user.id) > _PINNED


@pytest.mark.asyncio
async def test_signup_creates_the_auth_state_and_rating_rows(session: AsyncSession) -> None:
    app = _build_arena_app(session)

    status = await _signup(app, _signup_form(name="New Owner", email="state-owner@test.example"))

    user = await _user_by_email(session, "state-owner@test.example")
    assert status == 303
    assert user is not None
    assert user.auth_state is not None
    assert (user.session_version, user.precisa_trocar_senha) == (1, False)
    assert user.rating_state is not None
    assert (user.user_rating, user.solved_problems) == (0, 0)


@pytest.mark.asyncio
async def test_a_missing_state_row_blocks_token_identity_and_password_login(session: AsyncSession) -> None:
    user = await _make_user(session)
    user_id = user.id
    await _drop_state_row(session, user_id)
    user = await _reload(session, user_id)

    with pytest.raises(MissingAuthStateError):
        user.get_token_id()
    result = await arena_auth_service.efetuar_login(user.email_normalizado, _PASSWORD, session)
    assert result.status == UserOperationStatus.DATABASE_ERROR


@pytest.mark.asyncio
async def test_a_missing_state_row_rejects_an_existing_session(session: AsyncSession) -> None:
    app = _build_full_arena_app(session)
    user = await _make_user(session)
    token = str(
        app.state.jwt_service.criar(
            action=ArenaTokenAction.LOGIN, sub=user.id, expires_in=3600, extra_data={"tid": user.get_token_id()}
        )
    )
    await _drop_state_row(session, user.id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", token)
        response = await client.get("/probe/current-user")

    assert response.status_code == 200
    assert response.json()["user_id"] is None


@pytest.mark.asyncio
async def test_a_missing_state_row_blocks_otp_and_password_change_but_not_invalidation(
    session: AsyncSession, encrypted_columns: None
) -> None:
    user = await _make_user(session, usa_2fa=True)
    user_id = user.id
    await _drop_state_row(session, user_id)
    user = await _reload(session, user_id)

    otp = await validar_codigo_2fa(user, pyotp.TOTP(user.otp_secret).now(), session)
    assert otp.success is False
    assert otp.method_used == Autenticacao2FA.NOT_ENABLED
    old_hash = user.password_hash
    with pytest.raises(MissingAuthStateError):
        await apply_password_change(session, user, "AnotherStrong2!")
    assert user.password_hash == old_hash  # nothing was changed
    # An admin can still deactivate such an account: no session can be valid, so nothing to revoke.
    assert await user_service.invalidate_sessions(user, session) is True


@pytest.mark.asyncio
async def test_deleting_the_user_cascades_to_the_auth_state_row(session: AsyncSession) -> None:
    user = await _make_user(session)
    user_id = user.id

    await session.delete(user)
    await session.commit()

    remaining = await session.scalar(
        select(arena_user_auth_state.c.user_id).where(arena_user_auth_state.c.user_id == user_id)
    )
    assert remaining is None


@pytest.mark.asyncio
async def test_the_pending_2fa_token_carries_the_session_version_the_login_began_with(
    session: AsyncSession, encrypted_columns: None
) -> None:
    app = _build_full_arena_app(session)
    user = await _make_user(session, usa_2fa=True)

    token = arena_auth_service.set_pending_2fa_token(user, app.state.jwt_service)

    claims = app.state.jwt_service.validar(token)
    assert claims.extra_data is not None
    assert claims.extra_data[arena_auth_service.PENDING_2FA_SESSION_VERSION_CLAIM] == user.session_version == 3
