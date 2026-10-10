#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL proofs for the authentication state split out of ``arena_users``.

SQLite renders no ``FOR UPDATE`` and serialises its writers, so replay protection,
atomic ``session_version`` increments, the two-table password transaction and the
migration copy are checked here against real, independent connections. Follows the
"try, then skip" contract of the other ``*_postgresql.py`` modules.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pyotp
import pytest
import pytest_asyncio
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import NullPool

import arena.models.arena_users  # noqa: F401
from arena.config import settings
from arena.database import create_engine
from arena.models.arena_user_auth_state import ArenaUserAuthState
from arena.models.arena_users import ArenaUser
from arena.services.user_2fa_service import Autenticacao2FA, desativar_2fa, validar_codigo_2fa
from arena.services.user_auth_state_service import apply_password_change, bump_session_version
from arena.services.user_service import invalidate_sessions
from shared.enumerations import ArenaRole
from shared.services.arena_account_lifecycle import lock_arena_user
from tests.conftest import skip_unless_schema_at_head

_BLOCK_PROBE_SECONDS = 0.75
_OLD_PASSWORD = "OldStrongPass1!"
_NEW_PASSWORD = "NewStrongPass2!"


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


@pytest_asyncio.fixture
async def postgres_engine() -> AsyncIterator[AsyncEngine]:
    """Yield an engine bound to a real PostgreSQL database, or skip."""
    engine = create_engine(settings.db_url, poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise their own unwrapped errors
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        await skip_unless_schema_at_head(connection, safe_url)
        await connection.close()
        yield engine
    finally:
        await engine.dispose()


async def _seed(engine: AsyncEngine, *, session_version: int = 5, force_change: bool = False, otp: bool = False) -> str:
    """Commit one user with an auth-state row and return its id."""
    user_id = str(uuid.uuid4())
    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        user = ArenaUser(
            id=user_id,
            nome="Auth State Concurrency",
            username=f"auth-{user_id[:8]}",
            email_normalizado=f"auth-{user_id}@test.example",
            role=ArenaRole.ARENA_USER,
            ativo=True,
            email_confirmado=True,
            auth_state=ArenaUserAuthState(session_version=session_version, precisa_trocar_senha=force_change),
        )
        user.password = _OLD_PASSWORD
        if otp:
            user.usa_2fa = True
            user.otp_secret = pyotp.random_base32()
        session.add(user)
        await session.commit()
    return user_id


async def _delete(engine: AsyncEngine, *user_ids: str) -> None:
    """Remove seeded users; the auth-state rows go with them by cascade."""
    async with AsyncSession(bind=engine) as session:
        await session.execute(delete(ArenaUser).where(ArenaUser.id.in_(user_ids)))
        await session.commit()


async def _load(session: AsyncSession, user_id: str) -> ArenaUser:
    return (
        await session.execute(
            select(ArenaUser).where(ArenaUser.id == user_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_a_concurrent_second_use_of_the_same_otp_is_rejected(
    postgres_engine: AsyncEngine, encrypted_columns: None
) -> None:
    """The replay check and the write are serialized on the auth-state row."""
    user_id = await _seed(postgres_engine, otp=True)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as first:
            user_a = await _load(first, user_id)
            code = pyotp.TOTP(user_a.otp_secret).now()
            result_a = await validar_codigo_2fa(user_a, code, first)
            assert result_a.success is True

            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as second:
                user_b = await _load(second, user_id)
                pending = asyncio.create_task(validar_codigo_2fa(user_b, code, second))
                await asyncio.sleep(_BLOCK_PROBE_SECONDS)
                assert not pending.done(), "the second validation resolved while the first held the row lock"

                await first.commit()
                result_b = await asyncio.wait_for(pending, timeout=10)

        assert result_b.success is False
        assert result_b.method_used == Autenticacao2FA.REUSED
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_concurrent_session_version_bumps_are_not_lost(postgres_engine: AsyncEngine) -> None:
    """Twenty parallel invalidations advance the counter by exactly twenty."""
    user_id = await _seed(postgres_engine, session_version=7)

    async def bump() -> None:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            await bump_session_version(session, await _load(session, user_id))
            await session.commit()

    try:
        await asyncio.gather(*(bump() for _ in range(20)))
        async with AsyncSession(bind=postgres_engine) as session:
            assert (await _load(session, user_id)).session_version == 27
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_session_version_wraps_around_at_the_modulus(postgres_engine: AsyncEngine) -> None:
    user_id = await _seed(postgres_engine, session_version=65535)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            assert await bump_session_version(session, await _load(session, user_id)) == 0
            await session.commit()
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_password_change_rolls_back_across_both_tables(postgres_engine: AsyncEngine) -> None:
    """A failure after the two-table write restores the hash, flag, date and version together."""
    user_id = await _seed(postgres_engine, session_version=5, force_change=True)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            before = await _load(session, user_id)
            old_hash = before.password_hash
            await apply_password_change(session, before, _NEW_PASSWORD)
            assert before.session_version == 6
            await session.rollback()

        async with AsyncSession(bind=postgres_engine) as session:
            after = await _load(session, user_id)
            assert after.password_hash == old_hash
            assert after.check_password(_OLD_PASSWORD) is True
            assert after.precisa_trocar_senha is True
            assert after.session_version == 5
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_password_change_commits_both_tables_and_issues_a_matching_token(postgres_engine: AsyncEngine) -> None:
    user_id = await _seed(postgres_engine, session_version=5, force_change=True)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            user = await _load(session, user_id)
            old_token_id = user.get_token_id()
            await apply_password_change(session, user, _NEW_PASSWORD)
            # The ORM object already carries the returned version, before any commit or refresh.
            new_token_id = user.get_token_id()
            await session.commit()

        async with AsyncSession(bind=postgres_engine) as session:
            reloaded = await _load(session, user_id)
            assert reloaded.get_token_id() == new_token_id != old_token_id
            assert reloaded.precisa_trocar_senha is False
            assert reloaded.dta_marcacao_troca_senha is None
            assert reloaded.session_version == 6
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_migration_copy_preserves_session_state_and_existing_token_ids() -> None:
    """The expand migration carries session_version and the forced-change state over exactly.

    The old columns no longer exist at head, so the pre-expand ``arena_users`` shape is built in a scratch
    schema that is rolled back; the shared test database is never touched.
    """
    path = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "202610050002_add_arena_user_auth_state.py"
    spec = importlib.util.spec_from_file_location("auth_state_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    user_id = str(uuid.uuid4())
    password_hash = "$argon2id$v=19$m=65536,t=3,p=4$" + "x" * 40
    engine = create_engine(settings.db_url, poolclass=NullPool)
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise their own unwrapped errors
            pytest.skip(f"PostgreSQL is unavailable for tests: {exc}")
        schema = f"expand_{uuid.uuid4().hex}"
        transaction = await connection.begin()
        try:
            await connection.execute(text(f"CREATE SCHEMA {schema}"))
            # Only the scratch schema is visible, so the real arena_* tables can never be touched.
            await connection.execute(text(f"SET LOCAL search_path TO {schema}"))
            await connection.execute(
                text(
                    "CREATE TABLE arena_users (id VARCHAR(36) PRIMARY KEY, password_hash VARCHAR(255), "
                    "ultimo_login TIMESTAMPTZ, ultimo_otp VARCHAR(6), session_version INTEGER NOT NULL DEFAULT 0, "
                    "precisa_trocar_senha BOOLEAN NOT NULL DEFAULT false, dta_marcacao_troca_senha TIMESTAMPTZ)"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO arena_users (id, password_hash, session_version, precisa_trocar_senha, "
                    "dta_marcacao_troca_senha, ultimo_otp) VALUES (:id, :hash, 65535, true, now(), '123456')"
                ),
                {"id": user_id, "hash": password_hash},
            )

            def _upgrade(sync_connection: Connection) -> None:
                with Operations.context(MigrationContext.configure(sync_connection)):
                    migration.upgrade()

            await connection.run_sync(_upgrade)
            copied = (
                await connection.execute(
                    text(
                        "SELECT session_version, precisa_trocar_senha, dta_marcacao_troca_senha, ultimo_otp "
                        "FROM arena_user_auth_state WHERE user_id = :id"
                    ),
                    {"id": user_id},
                )
            ).one()
        finally:
            await transaction.rollback()
            await connection.close()
    finally:
        await engine.dispose()

    assert copied.session_version == 65535
    assert copied.precisa_trocar_senha is True
    assert copied.dta_marcacao_troca_senha is not None
    assert copied.ultimo_otp == "123456"
    # The JWT identity is a pure function of the id, the hash suffix and session_version, so a token issued
    # before the split still matches after the copy.
    user = ArenaUser(
        id=user_id, password_hash=password_hash, auth_state=ArenaUserAuthState(session_version=copied.session_version)
    )
    assert user.get_token_id() == f"{user_id}|{password_hash[-15:]}|65535"


@pytest.mark.asyncio
async def test_an_old_otp_is_rejected_after_2fa_was_disabled_and_sessions_revoked(
    postgres_engine: AsyncEngine, encrypted_columns: None
) -> None:
    """A login that began before the admin action holds stale 2FA state and must not complete."""
    user_id = await _seed(postgres_engine, session_version=5, otp=True)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as login:
            stale = await _load(login, user_id)
            code = pyotp.TOTP(stale.otp_secret).now()
            began_at_version = stale.session_version

            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as admin:
                target = await _load(admin, user_id)
                await desativar_2fa(target, admin)
                await invalidate_sessions(target, admin)
                await admin.commit()

            # The code is the one a stolen authenticator would still produce.
            with_version = await validar_codigo_2fa(stale, code, login, expected_session_version=began_at_version)
            assert with_version.success is False

            without_version = await validar_codigo_2fa(stale, code, login)
            assert without_version.success is False
            assert without_version.method_used == Autenticacao2FA.NOT_ENABLED
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_a_session_invalidated_during_the_login_rejects_a_valid_code(
    postgres_engine: AsyncEngine, encrypted_columns: None
) -> None:
    """With 2FA still enabled, a revoked session version alone rejects the code."""
    user_id = await _seed(postgres_engine, session_version=5, otp=True)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as login:
            stale = await _load(login, user_id)
            code = pyotp.TOTP(stale.otp_secret).now()
            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as admin:
                await invalidate_sessions(await _load(admin, user_id), admin)
                await admin.commit()

            result = await validar_codigo_2fa(stale, code, login, expected_session_version=5)
            assert result.success is False
            assert result.method_used == Autenticacao2FA.SESSION_CHANGED
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_a_password_change_does_not_deadlock_with_an_account_first_writer(postgres_engine: AsyncEngine) -> None:
    """Account deletion and the terms reset lock arena_users before the state row; so must the change."""
    user_id = await _seed(postgres_engine, session_version=5)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as admin:
            admin_user = await _load(admin, user_id)
            assert await lock_arena_user(admin, user_id) == user_id

            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as changer:
                user = await _load(changer, user_id)
                pending = asyncio.create_task(apply_password_change(changer, user, _NEW_PASSWORD))
                await asyncio.sleep(_BLOCK_PROBE_SECONDS)
                assert not pending.done(), "the change did not wait for the account row lock"

                # Writing the state row now would deadlock if the change already held it.
                await bump_session_version(admin, admin_user)
                await admin.commit()

                assert await asyncio.wait_for(pending, timeout=10) == 7
                await changer.commit()
    finally:
        await _delete(postgres_engine, user_id)
