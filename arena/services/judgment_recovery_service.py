#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Operator recovery for Arena judgments held after infrastructure failures."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submission_judgments, arena_submissions
from shared.enumerations import JudgmentStatus
from shared.queue_schema import ArenaSubmissionJob
from shared.services.arena_account_lifecycle import lock_arena_submission


@dataclass(frozen=True)
class HeldArenaJudgment:
    """Operator-facing metadata for one held judgment."""

    judgment_id: str
    submission_id: str
    held_at: datetime
    reason: str
    attempt_count: int


async def list_held_arena_judgments(session: AsyncSession) -> list[HeldArenaJudgment]:
    """List all non-terminal Arena judgments waiting for explicit repair."""
    rows = await session.execute(
        select(
            arena_submission_judgments.c.id,
            arena_submission_judgments.c.submission_id,
            arena_submission_judgments.c.held_at,
            arena_submission_judgments.c.hold_reason,
            arena_submission_judgments.c.operational_attempt_count,
        )
        .where(arena_submission_judgments.c.held_at.is_not(None))
        .order_by(arena_submission_judgments.c.held_at, arena_submission_judgments.c.id)
    )
    return [
        HeldArenaJudgment(
            judgment_id=str(row.id),
            submission_id=str(row.submission_id),
            held_at=row.held_at,
            reason=str(row.hold_reason),
            attempt_count=int(row.operational_attempt_count),
        )
        for row in rows
    ]


async def resume_held_arena_judgment(session: AsyncSession, *, judgment_id: str) -> ArenaSubmissionJob | None:
    """Reset one active held judgment and return its queue job.

    The caller commits before enqueueing. Reconciliation repairs a failed
    post-commit enqueue, so the database transition remains authoritative.

    Args:
        session: Active Arena database session.
        judgment_id: Explicit judgment identifier approved by an operator.

    Returns:
        Queue payload, or ``None`` when the judgment is absent, no longer active,
        or not held.
    """
    submission_id = await session.scalar(
        select(arena_submission_judgments.c.submission_id).where(arena_submission_judgments.c.id == judgment_id)
    )
    if submission_id is None or not await lock_arena_submission(session, str(submission_id)):
        return None

    active_created_at = (
        select(func.max(arena_submission_judgments.c.created_at))
        .where(
            arena_submission_judgments.c.submission_id == submission_id,
            arena_submission_judgments.c.status != JudgmentStatus.SUPERSEDED.value,
        )
        .scalar_subquery()
    )
    judgment = (
        (
            await session.execute(
                select(arena_submission_judgments)
                .where(
                    arena_submission_judgments.c.id == judgment_id,
                    arena_submission_judgments.c.created_at == active_created_at,
                    arena_submission_judgments.c.held_at.is_not(None),
                    arena_submission_judgments.c.status.in_(
                        (
                            JudgmentStatus.QUEUED.value,
                            JudgmentStatus.DISPATCHED.value,
                            JudgmentStatus.JUDGING.value,
                        )
                    ),
                )
                .with_for_update()
            )
        )
        .mappings()
        .one_or_none()
    )
    if judgment is None:
        return None

    submission = (
        await session.execute(
            select(
                arena_submissions.c.user_id,
                arena_submissions.c.problem_id,
                arena_submissions.c.language_id,
            ).where(arena_submissions.c.id == submission_id)
        )
    ).one()
    await session.execute(
        arena_submission_judgments.update()
        .where(
            and_(
                arena_submission_judgments.c.id == judgment_id,
                arena_submission_judgments.c.attempt_token == judgment["attempt_token"],
            )
        )
        .values(
            status=JudgmentStatus.QUEUED.value,
            attempt_token=None,
            worker_id=None,
            operational_attempt_count=0,
            last_operational_reason=None,
            retry_not_before=None,
            held_at=None,
            hold_reason=None,
            compile_log=None,
            error_message=None,
            started_at=None,
            finished_at=None,
        )
    )
    await session.flush()
    return ArenaSubmissionJob(
        judgment_id=judgment_id,
        submission_id=str(submission_id),
        user_id=str(submission.user_id),
        problem_id=str(submission.problem_id),
        language_id=str(submission.language_id),
        requeue_count=0,
    )
