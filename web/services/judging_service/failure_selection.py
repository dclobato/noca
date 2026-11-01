#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Which current judgments need operator intervention: one definition for every consumer.

The list, the counters, the dashboard warning, the batch preview and the batch
execution all select through this module, so a count can never disagree with
what a recovery would act on. A submission counts by its *current* judgment (the
newest one a rejudge has not superseded), never by a historical failure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shared.enumerations import TERMINAL_JUDGMENT_STATUSES, JudgmentStatus
from web.models import Contest, Problem, Submission, SubmissionJudgment
from web.services.judgment_utils import is_held_judgment

Condition = Literal["FAILED", "HELD"]
CONDITION_FAILED: Final[Condition] = "FAILED"
CONDITION_HELD: Final[Condition] = "HELD"
CONDITIONS: Final[tuple[Condition, ...]] = (CONDITION_FAILED, CONDITION_HELD)


@dataclass(frozen=True)
class FailureFilters:
    """Optional narrowing of the affected submissions; ``None`` means no restriction."""

    problem_id: str | None = None
    language_id: str | None = None
    condition: Condition | None = None

    def as_json(self) -> dict[str, str | None]:
        """Return the filters as stored on a batch (context only)."""
        return {"problem_id": self.problem_id, "language_id": self.language_id, "condition": self.condition}


@dataclass(frozen=True)
class InterventionCounts:
    """Current judgments that need an operator, by condition."""

    failed: int
    held: int

    @property
    def total(self) -> int:
        """Return the number of submissions needing intervention."""
        return self.failed + self.held


def condition_of(judgment: SubmissionJudgment) -> Condition | None:
    """Return the intervention condition of a loaded judgment, ``None`` when it needs none."""
    if is_held_judgment(judgment):
        return CONDITION_HELD
    if judgment.status == JudgmentStatus.FAILED and judgment.final_verdict is None:
        return CONDITION_FAILED
    return None


def _is_current() -> ColumnElement[bool]:
    """SQL predicate: no newer judgment of the submission is still unsuperseded."""
    newer = aliased(SubmissionJudgment)
    return ~exists().where(
        newer.submission_id == SubmissionJudgment.submission_id,
        newer.status != JudgmentStatus.SUPERSEDED,
        or_(
            newer.created_at > SubmissionJudgment.created_at,
            and_(newer.created_at == SubmissionJudgment.created_at, newer.id > SubmissionJudgment.id),
        ),
    )


def _held_clause() -> ColumnElement[bool]:
    return and_(
        SubmissionJudgment.held_at.is_not(None),
        SubmissionJudgment.status.not_in(tuple(TERMINAL_JUDGMENT_STATUSES)),
    )


def _failed_clause() -> ColumnElement[bool]:
    return and_(SubmissionJudgment.status == JudgmentStatus.FAILED, SubmissionJudgment.final_verdict.is_(None))


def _condition_clause(condition: Condition | None) -> ColumnElement[bool]:
    if condition == CONDITION_HELD:
        return _held_clause()
    if condition == CONDITION_FAILED:
        return _failed_clause()
    return or_(_held_clause(), _failed_clause())


def _intervention_where(contest: Contest, filters: FailureFilters | None) -> list[ColumnElement[bool]]:
    filters = filters or FailureFilters()
    clauses = [Problem.contest_id == contest.id, _is_current(), _condition_clause(filters.condition)]
    if filters.problem_id:
        clauses.append(Submission.problem_id == filters.problem_id)
    if filters.language_id:
        clauses.append(Submission.language_id == filters.language_id)
    return clauses


def intervention_query(contest: Contest, filters: FailureFilters | None = None) -> Select[tuple[str, str, int]]:
    """Build the ``(submission_id, judgment_id, is_held)`` selection for one contest.

    Args:
        contest: Contest the selection is limited to.
        filters: Optional problem, language and condition narrowing.

    Returns:
        A select over the current judgments needing intervention, ordered by submission time.
    """
    return (
        select(Submission.id, SubmissionJudgment.id, case((_held_clause(), 1), else_=0))
        .join(SubmissionJudgment, SubmissionJudgment.submission_id == Submission.id)
        .join(Problem, Problem.id == Submission.problem_id)
        .where(*_intervention_where(contest, filters))
        .order_by(Submission.created_at, Submission.id)
    )


def intervention_entities_query(
    contest: Contest, filters: FailureFilters | None = None
) -> Select[tuple[Submission, SubmissionJudgment]]:
    """Same selection as :func:`intervention_query`, returning the ORM rows for display."""
    return (
        select(Submission, SubmissionJudgment)
        .join(SubmissionJudgment, SubmissionJudgment.submission_id == Submission.id)
        .join(Problem, Problem.id == Submission.problem_id)
        .where(*_intervention_where(contest, filters))
        .order_by(Submission.created_at, Submission.id)
    )


async def count_interventions(
    session: AsyncSession, contest: Contest, filters: FailureFilters | None = None
) -> InterventionCounts:
    """Count the current judgments needing intervention, split into failed and held."""
    subquery = intervention_query(contest, filters).order_by(None).subquery()
    row = (
        await session.execute(select(func.count(), func.coalesce(func.sum(subquery.c[2]), 0)).select_from(subquery))
    ).one()
    total, held = int(row[0]), int(row[1])
    return InterventionCounts(failed=total - held, held=held)


async def list_intervention_ids(
    session: AsyncSession, contest: Contest, filters: FailureFilters | None = None
) -> list[tuple[str, str, Condition]]:
    """Return ``(submission_id, judgment_id, condition)`` for every match, across all pages."""
    rows = (await session.execute(intervention_query(contest, filters))).all()
    return [(row[0], row[1], CONDITION_HELD if row[2] else CONDITION_FAILED) for row in rows]
