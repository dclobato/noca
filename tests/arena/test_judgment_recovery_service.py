#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for explicit operator recovery of held Arena judgments."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.judgment_recovery_service import resume_held_arena_judgment
from scripts.arena.recover_judgments import _incident_rows
from shared.db_schema.arena import arena_submission_judgments, arena_submissions, arena_users
from shared.enumerations import ArenaRole, JudgmentStatus


async def test_resume_held_judgment_resets_recovery_state(session: AsyncSession) -> None:
    """An explicitly selected active hold becomes one clean queued attempt."""
    user_id = str(uuid.uuid4())
    submission_id = str(uuid.uuid4())
    judgment_id = str(uuid.uuid4())
    await session.execute(
        arena_users.insert().values(
            id=user_id,
            nome="Recovery User",
            email_normalizado=f"{user_id}@test.example",
            password_hash="x",
            role=ArenaRole.ARENA_USER,
        )
    )
    await session.execute(
        arena_submissions.insert().values(
            id=submission_id,
            user_id=user_id,
            problem_id=str(uuid.uuid4()),
            language_id="gcc-c17",
            source_code="int main(){}",
            source_hash="a" * 64,
            source_size_bytes=12,
        )
    )
    await session.execute(
        arena_submission_judgments.insert().values(
            id=judgment_id,
            submission_id=submission_id,
            status=JudgmentStatus.DISPATCHED.value,
            worker_id="failed-worker",
            attempt_token="failed-attempt",
            operational_attempt_count=4,
            last_operational_reason="database",
            held_at=datetime.now(UTC),
            hold_reason="retry_exhausted",
            error_message="old internal diagnostic",
        )
    )
    await session.flush()

    job = await resume_held_arena_judgment(session, judgment_id=judgment_id)

    assert job is not None
    assert job.judgment_id == judgment_id
    assert job.submission_id == submission_id
    row = (
        (
            await session.execute(
                select(arena_submission_judgments).where(arena_submission_judgments.c.id == judgment_id)
            )
        )
        .mappings()
        .one()
    )
    assert row["status"] == JudgmentStatus.QUEUED.value
    assert row["operational_attempt_count"] == 0
    assert row["attempt_token"] is None
    assert row["held_at"] is None
    assert row["hold_reason"] is None
    assert row["error_message"] is None


async def test_incident_inventory_requires_window_signature_and_explicit_ids(session: AsyncSession) -> None:
    """Historical recovery inventory cannot select unrelated failed judgments."""
    now = datetime.now(UTC)
    user_id = str(uuid.uuid4())
    await session.execute(
        arena_users.insert().values(
            id=user_id,
            nome="Incident User",
            email_normalizado=f"{user_id}@test.example",
            password_hash="x",
            role=ArenaRole.ARENA_USER,
        )
    )
    matching_id = str(uuid.uuid4())
    unrelated_id = str(uuid.uuid4())
    for judgment_id, error_message in (
        (matching_id, "Internal judge error: EncryptedString: SecretsManager has not been initialised."),
        (unrelated_id, "Internal judge error: unrelated failure"),
    ):
        submission_id = str(uuid.uuid4())
        await session.execute(
            arena_submissions.insert().values(
                id=submission_id,
                user_id=user_id,
                problem_id=str(uuid.uuid4()),
                language_id="gcc-c17",
                source_code="int main(){}",
                source_hash=judgment_id,
                source_size_bytes=12,
            )
        )
        await session.execute(
            arena_submission_judgments.insert().values(
                id=judgment_id,
                submission_id=submission_id,
                status=JudgmentStatus.FAILED.value,
                error_message=error_message,
                finished_at=now,
            )
        )
    await session.flush()

    rows = await _incident_rows(
        session,
        start=now - timedelta(minutes=1),
        end=now + timedelta(minutes=1),
        ids={matching_id, unrelated_id},
    )

    assert [str(row.id) for row in rows] == [matching_id]
