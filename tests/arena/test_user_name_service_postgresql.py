#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL proofs that name-source transitions serialize on the account lock (issue #281).

SQLite renders no ``FOR UPDATE`` and serialises its writers, so a decision taken
from state loaded before the lock can only be shown wrong against real,
independent connections. Follows the "try, then skip" contract of the other
``*_postgresql.py`` modules.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from arena.models.arena_user_google_identity import ArenaUserGoogleIdentity
from arena.services import google_identity_service, user_name_service
from tests.arena.test_arena_auth_state_postgresql import (
    _BLOCK_PROBE_SECONDS,
    _delete,
    _load,
    _seed,
    postgres_engine,  # noqa: F401 -- registers the fixture
)

_MANUAL = "Auth State Concurrency"
_GOOGLE = "Google Person"


async def _seed_linked(engine: AsyncEngine, *, following: bool) -> str:
    """Commit a user with a linked identity, optionally already following Google."""
    user_id = await _seed(engine)
    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        session.add(
            ArenaUserGoogleIdentity(
                user_id=user_id,
                google_sub=f"sub-{user_id}",
                google_email_verified=True,
                google_name=_GOOGLE,
                linked_at=datetime.now(UTC),
            )
        )
        await session.flush()
        if following:
            await user_name_service.select_name_source(session, user_id=user_id, use_google=True)
        await session.commit()
    return user_id


async def _identity(session: AsyncSession, user_id: str) -> ArenaUserGoogleIdentity | None:
    return (
        await session.execute(
            select(ArenaUserGoogleIdentity)
            .where(ArenaUserGoogleIdentity.user_id == user_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


@pytest.mark.asyncio
async def test_a_callback_holding_stale_state_does_not_overwrite_a_manual_edit(postgres_engine: AsyncEngine) -> None:  # noqa: F811
    """The callback loaded ``use_google_name=True``; the edit that turned it off commits first."""
    user_id = await _seed_linked(postgres_engine, following=True)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as callback:
            stale_user = await _load(callback, user_id)
            stale_identity = await _identity(callback, user_id)
            assert stale_identity is not None and stale_identity.use_google_name is True
            assert stale_user.nome == _GOOGLE

            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as editor:
                await user_name_service.set_manual_name(editor, user_id=user_id, name="Typed By Hand")

                pending = asyncio.create_task(
                    user_name_service.record_google_name_claim(
                        callback, user_id=user_id, identity_id=stale_identity.id, claim="Renamed At Google"
                    )
                )
                await asyncio.sleep(_BLOCK_PROBE_SECONDS)
                assert not pending.done(), "the callback decided while the manual edit held the account lock"

                await editor.commit()
            assert await asyncio.wait_for(pending, timeout=10) is False
            await callback.commit()

        async with AsyncSession(bind=postgres_engine) as session:
            identity = await _identity(session, user_id)
            assert identity is not None
            assert (await _load(session, user_id)).nome == "Typed By Hand"
            assert (identity.google_name, identity.use_google_name, identity.manual_name) == (
                "Renamed At Google",
                False,
                None,
            )
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_an_unlink_holding_stale_state_restores_a_name_selected_meanwhile(postgres_engine: AsyncEngine) -> None:  # noqa: F811
    """The unlink loaded ``use_google_name=False``; the selection of Google commits first."""
    user_id = await _seed_linked(postgres_engine, following=False)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as unlinker:
            stale_identity = await _identity(unlinker, user_id)
            assert stale_identity is not None and stale_identity.use_google_name is False

            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as selector:
                await user_name_service.select_name_source(selector, user_id=user_id, use_google=True)

                pending = asyncio.create_task(google_identity_service.unlink_identity(unlinker, stale_identity))
                await asyncio.sleep(_BLOCK_PROBE_SECONDS)
                assert not pending.done(), "the unlink decided while the selection held the account lock"

                await selector.commit()
            await asyncio.wait_for(pending, timeout=10)
            await unlinker.commit()

        async with AsyncSession(bind=postgres_engine) as session:
            assert await _identity(session, user_id) is None
            assert (await _load(session, user_id)).nome == _MANUAL, (
                "the account kept a Google name it can no longer leave"
            )
    finally:
        await _delete(postgres_engine, user_id)


async def _login_writes(engine: AsyncEngine, user_id: str, *, started: asyncio.Event, proceed: asyncio.Event) -> bool:
    """Run the identity writes of a Google login the way the callback orders them.

    Returns whether the identity was still linked. ``started`` is set once the
    identity is resolved and ``proceed`` gates the step that takes the lock, so
    a test can place another transaction exactly between the two.
    """
    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        identity = await _identity(session, user_id)
        assert identity is not None
        started.set()
        await proceed.wait()
        if not await google_identity_service.lock_linked_identity(session, identity):
            await session.rollback()
            return False
        await google_identity_service.update_picture_claim(
            session, identity, "https://lh3.googleusercontent.com/a/changed"
        )
        await user_name_service.record_google_name_claim(
            session, user_id=user_id, identity_id=identity.id, claim="Renamed At Google"
        )
        await google_identity_service.touch_last_login(session, identity)
        await session.commit()
        return True


async def _select(engine: AsyncEngine, user_id: str, *, use_google: bool) -> None:
    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        await user_name_service.select_name_source(session, user_id=user_id, use_google=use_google)
        await session.commit()


async def _manual_edit(engine: AsyncEngine, user_id: str, name: str) -> None:
    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        await user_name_service.set_manual_name(session, user_id=user_id, name=name)
        await session.commit()


@pytest.mark.asyncio
async def test_google_logins_and_name_changes_never_deadlock(postgres_engine: AsyncEngine) -> None:  # noqa: F811
    """Logins, selections and edits racing on one account all finish.

    With the picture claim flushed before the account lock, a login held the
    identity row and waited for the account while a name change held the
    account and waited for the identity row (PostgreSQL ``40P01``).
    """
    user_id = await _seed_linked(postgres_engine, following=False)
    go = asyncio.Event()
    go.set()
    try:
        for round_number in range(12):
            linked, *_ = await asyncio.wait_for(
                asyncio.gather(
                    _login_writes(postgres_engine, user_id, started=asyncio.Event(), proceed=go),
                    _select(postgres_engine, user_id, use_google=round_number % 2 == 0),
                    _manual_edit(postgres_engine, user_id, f"Typed {round_number}"),
                ),
                timeout=30,
            )
            assert linked is True
        async with AsyncSession(bind=postgres_engine) as session:
            identity = await _identity(session, user_id)
            assert identity is not None
            assert identity.google_name == "Renamed At Google"
            assert (identity.manual_name is not None) == identity.use_google_name
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_a_name_change_waits_for_a_login_that_is_writing_the_identity(
    postgres_engine: AsyncEngine,  # noqa: F811
) -> None:
    """The login's identity writes happen under the account lock a name change waits for."""
    user_id = await _seed_linked(postgres_engine, following=False)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as login:
            identity = await _identity(login, user_id)
            assert identity is not None
            assert await google_identity_service.lock_linked_identity(login, identity) is True
            await google_identity_service.update_picture_claim(login, identity, "https://lh3.googleusercontent.com/a/x")

            async def select_google() -> bool:
                async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
                    changed = await user_name_service.select_name_source(session, user_id=user_id, use_google=True)
                    await session.commit()
                    return changed

            pending = asyncio.create_task(select_google())
            await asyncio.sleep(_BLOCK_PROBE_SECONDS)
            assert not pending.done(), "the name change went ahead while a login held the account lock"

            await user_name_service.record_google_name_claim(
                login, user_id=user_id, identity_id=identity.id, claim="Renamed At Google"
            )
            await login.commit()
            assert await asyncio.wait_for(pending, timeout=10) is True

        async with AsyncSession(bind=postgres_engine) as session:
            assert (await _load(session, user_id)).nome == "Renamed At Google"
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_a_login_for_a_replaced_identity_writes_nothing(postgres_engine: AsyncEngine) -> None:  # noqa: F811
    """The identity is unlinked and another Google account linked between resolution and the lock."""
    user_id = await _seed_linked(postgres_engine, following=False)
    started, proceed = asyncio.Event(), asyncio.Event()
    try:
        login = asyncio.create_task(_login_writes(postgres_engine, user_id, started=started, proceed=proceed))
        await started.wait()

        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            original = await _identity(session, user_id)
            assert original is not None
            original_id = original.id
            await google_identity_service.unlink_identity(session, original)
            session.add(
                ArenaUserGoogleIdentity(
                    user_id=user_id,
                    google_sub=f"replacement-{user_id}",
                    google_email_verified=True,
                    google_name="Replacement Person",
                    linked_at=datetime.now(UTC),
                )
            )
            await session.flush()
            await user_name_service.select_name_source(session, user_id=user_id, use_google=True)
            await session.commit()

        proceed.set()
        assert await asyncio.wait_for(login, timeout=10) is False

        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            # Even a caller that skipped the check cannot write the old subject's claim.
            assert (
                await user_name_service.record_google_name_claim(
                    session, user_id=user_id, identity_id=original_id, claim="Old Subject"
                )
                is False
            )
            await session.commit()
            replacement = await _identity(session, user_id)
            assert replacement is not None
            assert (replacement.google_name, replacement.google_picture_url, replacement.last_login_at) == (
                "Replacement Person",
                None,
                None,
            )
            assert (await _load(session, user_id)).nome == "Replacement Person"
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_concurrent_selections_keep_one_backup(postgres_engine: AsyncEngine) -> None:  # noqa: F811
    """Racing selections of Google never store the Google name as the manual backup."""
    user_id = await _seed_linked(postgres_engine, following=False)

    async def select_google() -> bool:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            changed = await user_name_service.select_name_source(session, user_id=user_id, use_google=True)
            await session.commit()
            return changed

    try:
        results = await asyncio.gather(*(select_google() for _ in range(8)))
        assert sum(results) == 1
        async with AsyncSession(bind=postgres_engine) as session:
            identity = await _identity(session, user_id)
            assert identity is not None
            assert (identity.manual_name, identity.use_google_name) == (_MANUAL, True)
            assert (await _load(session, user_id)).nome == _GOOGLE
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
async def test_rollback_restores_name_backup_and_choice_together(postgres_engine: AsyncEngine) -> None:  # noqa: F811
    user_id = await _seed_linked(postgres_engine, following=False)
    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as session:
            await user_name_service.select_name_source(session, user_id=user_id, use_google=True)
            await session.rollback()

        async with AsyncSession(bind=postgres_engine) as session:
            identity = await _identity(session, user_id)
            assert identity is not None
            assert (identity.manual_name, identity.use_google_name) == (None, False)
            assert (await _load(session, user_id)).nome == _MANUAL
    finally:
        await _delete(postgres_engine, user_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    ["use_google_name = true", "manual_name = 'Stray Backup'"],
)
async def test_the_database_refuses_a_choice_without_its_backup(postgres_engine: AsyncEngine, assignment: str) -> None:  # noqa: F811
    """The invariant holds against a writer that bypasses the service."""
    user_id = await _seed_linked(postgres_engine, following=False)
    try:
        async with AsyncSession(bind=postgres_engine) as session:
            with pytest.raises(IntegrityError):
                await session.execute(
                    text(f"UPDATE arena_user_google_identities SET {assignment} WHERE user_id = :user_id"),  # noqa: S608
                    {"user_id": user_id},
                )
    finally:
        await _delete(postgres_engine, user_id)
