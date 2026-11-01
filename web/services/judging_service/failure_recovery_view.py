#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Read models for the failure list and for a prepared or completed recovery batch."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.services.pagination_service import Pagination
from web.models import (
    Contest,
    JudgmentRecoveryBatch,
    JudgmentRecoveryBatchItem,
    Submission,
    SubmissionJudgment,
)
from web.services.judging_service.failure_selection import (
    FailureFilters,
    condition_of,
    intervention_entities_query,
)

PER_PAGE = 50
_REASON_LIMIT = 200


@dataclass(frozen=True)
class FailureRow:
    """One current judgment needing intervention, with enough context to locate it."""

    submission_id: str
    team: str
    problem: str
    language: str
    condition: str
    reason: str
    judgment_at: datetime


def _row(submission: Submission, judgment: SubmissionJudgment, problem_label: str, language: str) -> FailureRow:
    held = condition_of(judgment) == "HELD"
    detail = judgment.hold_reason or judgment.last_operational_reason if held else judgment.error_message
    return FailureRow(
        submission_id=submission.id,
        team=submission.team.fullname or submission.team.username,
        problem=problem_label,
        language=language,
        condition="HELD" if held else "FAILED",
        reason=(detail or "")[:_REASON_LIMIT],
        judgment_at=judgment.held_at or judgment.finished_at or judgment.created_at if held else judgment.created_at,
    )


async def list_failures(
    session: AsyncSession,
    contest: Contest,
    filters: FailureFilters,
    problem_labels: dict[str, str],
    *,
    page: int = 1,
) -> Pagination[FailureRow]:
    """Return one page of the current judgments needing intervention, oldest submission first.

    Args:
        session: Active database session.
        contest: Contest from the route context.
        filters: Problem, language and condition filters.
        problem_labels: Display label per problem id of this contest.
        page: One-based page.
    """
    query = intervention_entities_query(contest, filters)
    total = int(await session.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0)
    page = max(1, page)
    rows = (
        await session.execute(
            query.options(selectinload(Submission.team), selectinload(Submission.language))
            .limit(PER_PAGE)
            .offset((page - 1) * PER_PAGE)
        )
    ).all()
    items = [
        _row(sub, judgment, problem_labels.get(sub.problem_id, ""), sub.language.name if sub.language else "")
        for sub, judgment in rows
    ]
    return Pagination(items=items, page=page, per_page=PER_PAGE, total=total)


@dataclass(frozen=True)
class BatchView:
    """A recovery batch with its distribution and one page of items."""

    batch: JudgmentRecoveryBatch
    items: Pagination[JudgmentRecoveryBatchItem]
    by_condition: Counter[str]
    by_problem: Counter[str]
    by_language: Counter[str]
    by_skip_reason: Counter[str]


async def load_batch_view(
    session: AsyncSession, contest: Contest, batch_id: str, problem_labels: dict[str, str], *, page: int = 1
) -> BatchView:
    """Load a batch of this contest for the preview/result page.

    Raises:
        HTTPException: 404 when the batch does not exist in this contest (or was pruned).
    """
    batch = await session.scalar(
        select(JudgmentRecoveryBatch).where(
            JudgmentRecoveryBatch.id == batch_id, JudgmentRecoveryBatch.contest_id == contest.id
        )
    )
    if batch is None:
        raise HTTPException(status_code=404)
    all_items = (
        (
            await session.execute(
                select(JudgmentRecoveryBatchItem)
                .where(JudgmentRecoveryBatchItem.batch_id == batch.id)
                .options(
                    selectinload(JudgmentRecoveryBatchItem.submission).selectinload(Submission.team),
                    selectinload(JudgmentRecoveryBatchItem.submission).selectinload(Submission.language),
                )
                .order_by(JudgmentRecoveryBatchItem.id)
            )
        )
        .scalars()
        .all()
    )
    page = max(1, page)
    window = all_items[(page - 1) * PER_PAGE : page * PER_PAGE]
    return BatchView(
        batch=batch,
        items=Pagination(items=window, page=page, per_page=PER_PAGE, total=len(all_items)),
        by_condition=Counter(item.observed_condition for item in all_items),
        by_problem=Counter(problem_labels.get(item.submission.problem_id, "?") for item in all_items),
        by_language=Counter(item.submission.language.name for item in all_items),
        by_skip_reason=Counter(item.skip_reason for item in all_items if item.skip_reason),
    )
