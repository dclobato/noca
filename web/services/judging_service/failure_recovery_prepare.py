#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Prepare a failure-recovery batch: fix the selection on the server before anything runs."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from web.models import Contest, JudgmentRecoveryBatch, JudgmentRecoveryBatchItem, UberAdmin, User
from web.services.judging_service.failure_selection import (
    CONDITIONS,
    FailureFilters,
    list_intervention_ids,
)
from web.services.judging_service.permissions import can_supervise_judgment

#: How long an unconfirmed preview is kept. A product rule, not a deployment knob.
PREPARED_BATCH_TTL: Final[timedelta] = timedelta(days=7)
SELECTION_ROWS: Final = "rows"
SELECTION_ALL_FILTERED: Final = "all_filtered"


def ensure_can_recover(actor: User | UberAdmin, contest: Contest) -> None:
    """Allow only the chief judge, contest admins and uberadmins to touch recovery batches.

    Raises:
        HTTPException: 403 for everyone else.
    """
    if not can_supervise_judgment(actor, contest):
        raise HTTPException(status_code=403)


def is_batch_author(batch: JudgmentRecoveryBatch, actor: User | UberAdmin) -> bool:
    """Return whether ``actor`` prepared ``batch`` (user and uberadmin ids live in separate tables)."""
    if isinstance(actor, UberAdmin):
        return batch.actor_uberadmin_id == actor.id
    return batch.actor_user_id == actor.id


async def prune_abandoned_batches(session: AsyncSession, contest: Contest, *, now: datetime | None = None) -> int:
    """Delete this contest's unconfirmed previews older than :data:`PREPARED_BATCH_TTL`.

    Only ``PREPARED`` rows are candidates. They are claimed ``FOR UPDATE SKIP LOCKED``
    and the status is re-checked in the ``DELETE``, so a batch a concurrent confirmation
    is completing (or has just completed) is never removed. Completed batches are the
    audit trail of an executed operation and are never pruned.

    Returns:
        The number of previews deleted.
    """
    cutoff = (now or datetime.now(UTC)) - PREPARED_BATCH_TTL
    stale_ids = (
        (
            await session.scalars(
                select(JudgmentRecoveryBatch.id)
                .where(
                    JudgmentRecoveryBatch.contest_id == contest.id,
                    JudgmentRecoveryBatch.status == "PREPARED",
                    JudgmentRecoveryBatch.created_at < cutoff,
                )
                .with_for_update(skip_locked=True)
            )
        )
        .unique()
        .all()
    )
    if not stale_ids:
        return 0
    await session.execute(delete(JudgmentRecoveryBatchItem).where(JudgmentRecoveryBatchItem.batch_id.in_(stale_ids)))
    result = await session.execute(
        delete(JudgmentRecoveryBatch).where(
            JudgmentRecoveryBatch.id.in_(stale_ids), JudgmentRecoveryBatch.status == "PREPARED"
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def prepare_recovery_batch(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    *,
    filters: FailureFilters,
    submission_ids: Collection[str] | None,
) -> JudgmentRecoveryBatch:
    """Persist the fixed set of current judgments a later confirmation may recover.

    With ``submission_ids`` the batch holds exactly the ticked submissions that still
    need intervention; without it, every match of ``filters`` on every page. Client ids
    never widen the set: each must be a current failed or held judgment of this contest.

    Args:
        session: Active database session.
        contest: Contest from the authenticated route context.
        actor: Requester, who becomes the only actor allowed to confirm.
        filters: Problem, language and condition the operator filtered by (context for
            ``all_filtered``).
        submission_ids: Ticked submissions, or ``None`` for all filtered results.

    Raises:
        HTTPException: 403 without recovery permission; 400 when nothing is selected.
    """
    ensure_can_recover(actor, contest)
    await prune_abandoned_batches(session, contest)

    if submission_ids is None:
        mode = SELECTION_ALL_FILTERED
        matches = await list_intervention_ids(session, contest, filters)
    else:
        mode = SELECTION_ROWS
        wanted = set(submission_ids)
        matches = [m for m in await list_intervention_ids(session, contest, None) if m[0] in wanted]
    if not matches:
        raise HTTPException(status_code=400, detail="No failed or held submissions match the selection.")
    if filters.condition is not None and filters.condition not in CONDITIONS:
        raise HTTPException(status_code=400, detail="Unknown condition filter.")

    batch = JudgmentRecoveryBatch(
        id=str(uuid4()),
        contest_id=contest.id,
        actor_user_id=actor.id if isinstance(actor, User) else None,
        actor_uberadmin_id=actor.id if isinstance(actor, UberAdmin) else None,
        selection_mode=mode,
        filters=filters.as_json(),
        status="PREPARED",
        selected_count=len(matches),
        recovered_count=0,
        skipped_count=0,
    )
    session.add(batch)
    await session.flush()
    session.add_all(
        JudgmentRecoveryBatchItem(
            id=str(uuid4()),
            batch_id=batch.id,
            submission_id=submission_id,
            origin_judgment_id=judgment_id,
            observed_condition=condition,
            result="PENDING",
        )
        for submission_id, judgment_id, condition in matches
    )
    await session.flush()
    return batch


async def cancel_recovery_batch(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, batch_id: str
) -> bool:
    """Delete an unconfirmed preview. Nothing was superseded or published, so nothing else changes.

    Returns:
        ``True`` when a ``PREPARED`` batch of this contest and author was deleted.

    Raises:
        HTTPException: 403 without permission or when someone else prepared the batch.
    """
    ensure_can_recover(actor, contest)
    await prune_abandoned_batches(session, contest)
    batch = await session.scalar(
        select(JudgmentRecoveryBatch)
        .where(JudgmentRecoveryBatch.id == batch_id, JudgmentRecoveryBatch.contest_id == contest.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if batch is None or batch.status != "PREPARED":
        return False
    if not is_batch_author(batch, actor):
        raise HTTPException(status_code=403)
    await session.execute(delete(JudgmentRecoveryBatchItem).where(JudgmentRecoveryBatchItem.batch_id == batch.id))
    await session.delete(batch)
    await session.flush()
    return True
