#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the Arena account locks taken by background writers.

The locks run inside autojudge, which never initialises a SecretsManager: they
must therefore not touch the account's ``EncryptedString`` columns. These tests
run with the global SecretsManager unset, exactly as autojudge does in
production, so a lock that reads an encrypted column fails them.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import custom_types
from shared.db_schema.arena import arena_submissions, arena_users
from shared.enumerations import ArenaRole
from shared.services.arena_account_lifecycle import lock_arena_submission, lock_arena_user

pytestmark = pytest.mark.asyncio

# Passes the "already encrypted" check on write, so seeding needs no SecretsManager.
_STORED_SECRET = "v1:ZmFrZS1jaXBoZXJ0ZXh0"


@pytest.fixture(autouse=True)
def _no_secrets_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run as autojudge does, with no SecretsManager registered."""
    monkeypatch.setattr(custom_types, "_secrets_manager", None)


async def _user_with_secrets(session: AsyncSession) -> str:
    """Insert an account carrying both encrypted columns; return its id."""
    user_id = str(uuid.uuid4())
    await session.execute(
        arena_users.insert().values(
            id=user_id,
            nome="Locked User",
            email_normalizado=f"{user_id}@test.example",
            password_hash="x",
            role=ArenaRole.ARENA_USER,
            _otp_secret=_STORED_SECRET,
            _ai_api_key=_STORED_SECRET,
        )
    )
    return user_id


async def _submission(session: AsyncSession, user_id: str) -> str:
    """Insert a minimal submission owned by ``user_id``; return its id."""
    submission_id = str(uuid.uuid4())
    await session.execute(
        arena_submissions.insert().values(
            id=submission_id,
            user_id=user_id,
            problem_id=str(uuid.uuid4()),
            language_id="gcc-c17",
            source_code="int main(){}",
            source_hash=submission_id,
            source_size_bytes=12,
        )
    )
    return submission_id


async def test_lock_arena_user_reads_no_encrypted_column(session: AsyncSession) -> None:
    """Locking an account with 2FA and an AI key set needs no SecretsManager."""
    user_id = await _user_with_secrets(session)

    assert await lock_arena_user(session, user_id) == user_id


async def test_lock_arena_user_returns_none_for_deleted_account(session: AsyncSession) -> None:
    """A vanished account is reported missing rather than locked."""
    user_id = await _user_with_secrets(session)
    await session.execute(arena_users.delete().where(arena_users.c.id == user_id))

    assert await lock_arena_user(session, user_id) is None


async def test_lock_arena_submission_succeeds_without_secrets_manager(session: AsyncSession) -> None:
    """A verdict write locks a 2FA account's submission instead of failing to judge."""
    user_id = await _user_with_secrets(session)
    submission_id = await _submission(session, user_id)

    assert await lock_arena_submission(session, submission_id) is True


async def test_lock_arena_submission_returns_false_for_deleted_user(session: AsyncSession) -> None:
    """A submission whose account is gone is reported deleted, not locked."""
    user_id = await _user_with_secrets(session)
    submission_id = await _submission(session, user_id)
    await session.execute(arena_users.delete().where(arena_users.c.id == user_id))

    assert await lock_arena_submission(session, submission_id) is False
