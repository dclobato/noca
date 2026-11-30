#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Safe retirement, draft deletion, and exceptional purge of Arena problems."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from shared.db_schema.arena import (
    arena_ai_batch_jobs,
    arena_ai_credit_transactions,
    arena_badge_cycle_state,
    arena_classes,
    arena_problem_category_map,
    arena_problem_custom_validators,
    arena_problem_favorites,
    arena_problem_rating_history,
    arena_problem_ratings,
    arena_problem_set_membership_snapshots,
    arena_problem_set_problem_snapshots,
    arena_problem_set_problems,
    arena_problem_set_result_snapshots,
    arena_problem_set_verdict_count_snapshots,
    arena_problem_sets,
    arena_problem_solvers,
    arena_problem_statistics,
    arena_problem_tried,
    arena_sample_interactions,
    arena_submission_ai_reviews,
    arena_submission_interactive_attempts,
    arena_submission_judgments,
    arena_submission_output_checker_attempts,
    arena_submission_teacher_feedback,
    arena_submission_test_results,
    arena_submissions,
    arena_test_cases,
    arena_user_badges,
    arena_users,
)
from shared.enumerations import (
    ARENA_AI_BATCH_JOB_TERMINAL_STATUSES,
    TERMINAL_JUDGMENT_STATUSES,
    CustomValidatorCandidateState,
)
from shared.services.arena_account_lifecycle import lock_arena_derived_data, lock_arena_user
from shared.services.file_quarantine import FileQuarantine
from shared.services.public_export_generation import bump_public_export_generation
from shared.services.testcase_files import get_problem_testcase_dir


class ProblemLifecycleError(RuntimeError):
    """Base error for an Arena problem lifecycle operation."""


class ProblemLifecycleNotFoundError(ProblemLifecycleError):
    """Raised when a problem disappears before it can be locked."""


class ProblemLifecycleConflictError(ProblemLifecycleError):
    """Raised when dependencies or state make an operation unsafe."""


@dataclass(frozen=True, slots=True)
class ProblemSetImpact:
    """One problem-set membership affected by a lifecycle operation."""

    set_id: str
    set_name: str
    class_id: str
    class_name: str
    manager_id: str
    manager_name: str
    manager_email: str
    starts_on: datetime | None
    deadline: datetime | None
    membership_frozen_at: datetime | None


@dataclass(frozen=True, slots=True)
class ProblemDraftDeletionBlockers:
    """Dependencies that prevent ordinary deletion of a problem draft."""

    submission_count: int
    sets: tuple[ProblemSetImpact, ...]

    @property
    def summary(self) -> str:
        """Return one sentence naming every kind of dependency present."""
        submissions = "submission" if self.submission_count == 1 else "submissions"
        set_count = len(self.sets)
        sets = "problem set" if set_count == 1 else "problem sets"
        if self.submission_count and set_count:
            return f"This problem has {self.submission_count} {submissions} and is assigned to {set_count} {sets}."
        if self.submission_count:
            return f"This problem has {self.submission_count} {submissions}."
        return f"This problem is assigned to {set_count} {sets}."

    @property
    def conflict_message(self) -> str:
        """Return the refusal message for an unretired problem with dependencies."""
        if self.submission_count and self.sets:
            return (
                f"{self.summary} Retire it instead to preserve student work and assignments, then contact the "
                "managing teacher if it must be removed or replaced."
            )
        if self.submission_count:
            return f"{self.summary} Retire it instead to preserve student work."
        return (
            f"{self.summary} Retire it instead to preserve those assignments, then contact the managing teacher "
            "if it must be removed or replaced."
        )

    @property
    def retired_message(self) -> str:
        """Return the dependency explanation for an already-retired problem."""
        if self.submission_count and self.sets:
            return (
                f"{self.summary} Student work and assignments remain preserved. Contact the managing teacher if "
                "the problem must be removed or replaced."
            )
        if self.submission_count:
            return f"{self.summary} Student work remains preserved."
        return (
            f"{self.summary} The assignments remain preserved. Contact the managing teacher if the problem must be "
            "removed or replaced."
        )


@dataclass(frozen=True, slots=True)
class ProblemLifecycleImpact:
    """Reviewable dependency inventory for deletion or purge."""

    problem_id: str
    arena_number: int
    title: str
    artifact_generation: int
    enabled: bool
    retired_at: datetime | None
    submission_count: int
    judgment_count: int
    nonterminal_judgment_count: int
    ai_job_count: int
    nonterminal_ai_job_count: int
    validation_pending: bool
    dependent_counts: tuple[tuple[str, int], ...]
    sets: tuple[ProblemSetImpact, ...]

    @property
    def confirmation_token(self) -> str:
        """Return a token that changes whenever the reviewed impact changes."""
        set_fingerprint = ",".join(
            f"{item.set_id}/{item.manager_id}/{item.deadline}/{item.membership_frozen_at}" for item in self.sets
        )
        count_fingerprint = ",".join(f"{name}={count}" for name, count in self.dependent_counts)
        return (
            f"{self.problem_id}:{self.artifact_generation}:{self.enabled}:{self.retired_at}:"
            f"{self.submission_count}:{self.judgment_count}:{self.nonterminal_judgment_count}:"
            f"{self.ai_job_count}:{self.nonterminal_ai_job_count}:{self.validation_pending}:"
            f"{set_fingerprint}:{count_fingerprint}"
        )


@dataclass(slots=True)
class PreparedProblemRemoval:
    """A database deletion paired with filesystem state awaiting commit."""

    impact: ProblemLifecycleImpact
    quarantine: FileQuarantine


async def _problem_set_impacts(session: AsyncSession, problem_id: str) -> tuple[ProblemSetImpact, ...]:
    rows = await session.execute(
        select(
            arena_problem_sets.c.id,
            arena_problem_sets.c.name,
            arena_problem_sets.c.class_id,
            arena_classes.c.name.label("class_name"),
            arena_classes.c.teacher_id,
            arena_users.c.nome.label("manager_name"),
            arena_users.c.email_normalizado.label("manager_email"),
            arena_problem_sets.c.starts_on,
            arena_problem_sets.c.deadline,
            arena_problem_sets.c.membership_frozen_at,
        )
        .select_from(
            arena_problem_set_problems.join(
                arena_problem_sets,
                arena_problem_set_problems.c.problem_set_id == arena_problem_sets.c.id,
            )
            .join(arena_classes, arena_problem_sets.c.class_id == arena_classes.c.id)
            .join(arena_users, arena_classes.c.teacher_id == arena_users.c.id)
        )
        .where(arena_problem_set_problems.c.problem_id == problem_id)
        .order_by(arena_problem_sets.c.id)
    )
    return tuple(
        ProblemSetImpact(
            set_id=row.id,
            set_name=row.name,
            class_id=row.class_id,
            class_name=row.class_name,
            manager_id=row.teacher_id,
            manager_name=row.manager_name,
            manager_email=row.manager_email,
            starts_on=row.starts_on,
            deadline=row.deadline,
            membership_frozen_at=row.membership_frozen_at,
        )
        for row in rows
    )


async def inspect_problem_draft_deletion_blockers(
    session: AsyncSession,
    problem_id: str,
) -> ProblemDraftDeletionBlockers:
    """Return the lightweight dependency inventory used by ordinary deletion."""
    if await session.get(ArenaProblem, problem_id) is None:
        raise ProblemLifecycleNotFoundError("Problem not found.")
    submission_count = int(
        await session.scalar(
            select(func.count()).select_from(arena_submissions).where(arena_submissions.c.problem_id == problem_id)
        )
        or 0
    )
    return ProblemDraftDeletionBlockers(
        submission_count=submission_count,
        sets=await _problem_set_impacts(session, problem_id),
    )


async def _count(session: AsyncSession, table: Any, *clauses: Any) -> int:
    """Count rows in one dependency table."""
    return int(await session.scalar(select(func.count()).select_from(table).where(*clauses)) or 0)


async def inspect_problem_impact(session: AsyncSession, problem_id: str) -> ProblemLifecycleImpact:
    """Return exact database impact for a problem at the current instant."""
    problem = await session.get(ArenaProblem, problem_id)
    if problem is None:
        raise ProblemLifecycleNotFoundError("Problem not found.")
    submission_ids = select(arena_submissions.c.id).where(arena_submissions.c.problem_id == problem_id)
    terminal_judgments = [status.value for status in TERMINAL_JUDGMENT_STATUSES]
    deletion_blockers = await inspect_problem_draft_deletion_blockers(session, problem_id)
    judgment_count = int(
        await session.scalar(
            select(func.count())
            .select_from(arena_submission_judgments)
            .where(arena_submission_judgments.c.submission_id.in_(submission_ids))
        )
        or 0
    )
    nonterminal_judgment_count = int(
        await session.scalar(
            select(func.count())
            .select_from(arena_submission_judgments)
            .where(
                arena_submission_judgments.c.submission_id.in_(submission_ids),
                arena_submission_judgments.c.status.not_in(terminal_judgments),
            )
        )
        or 0
    )
    ai_job_count = int(
        await session.scalar(
            select(func.count())
            .select_from(arena_ai_batch_jobs)
            .where(arena_ai_batch_jobs.c.submission_id.in_(submission_ids))
        )
        or 0
    )
    nonterminal_ai_job_count = int(
        await session.scalar(
            select(func.count())
            .select_from(arena_ai_batch_jobs)
            .where(
                arena_ai_batch_jobs.c.submission_id.in_(submission_ids),
                arena_ai_batch_jobs.c.local_status.not_in(ARENA_AI_BATCH_JOB_TERMINAL_STATUSES),
            )
        )
        or 0
    )
    validation_pending = bool(
        await session.scalar(
            select(arena_problem_custom_validators.c.problem_id).where(
                arena_problem_custom_validators.c.problem_id == problem_id,
                arena_problem_custom_validators.c.candidate_state == CustomValidatorCandidateState.PENDING,
            )
        )
    )
    judgment_ids = select(arena_submission_judgments.c.id).where(
        arena_submission_judgments.c.submission_id.in_(submission_ids)
    )
    membership_keys = select(
        arena_problem_set_membership_snapshots.c.problem_set_id,
        arena_problem_set_membership_snapshots.c.snapshot_problem_key,
    ).where(arena_problem_set_membership_snapshots.c.problem_id == problem_id)
    dependent_counts = (
        (
            "validator or checker",
            await _count(
                session,
                arena_problem_custom_validators,
                arena_problem_custom_validators.c.problem_id == problem_id,
            ),
        ),
        (
            "sample interactions",
            await _count(session, arena_sample_interactions, arena_sample_interactions.c.problem_id == problem_id),
        ),
        (
            "AI reviews",
            await _count(
                session, arena_submission_ai_reviews, arena_submission_ai_reviews.c.submission_id.in_(submission_ids)
            ),
        ),
        (
            "AI credit references retained",
            await _count(
                session,
                arena_ai_credit_transactions,
                arena_ai_credit_transactions.c.submission_id.in_(submission_ids),
            ),
        ),
        (
            "teacher feedback",
            await _count(
                session,
                arena_submission_teacher_feedback,
                arena_submission_teacher_feedback.c.submission_id.in_(submission_ids),
            ),
        ),
        (
            "badge awards",
            await _count(session, arena_user_badges, arena_user_badges.c.submission_id.in_(submission_ids)),
        ),
        (
            "test results",
            await _count(
                session, arena_submission_test_results, arena_submission_test_results.c.judgment_id.in_(judgment_ids)
            ),
        ),
        (
            "interactive attempts",
            await _count(
                session,
                arena_submission_interactive_attempts,
                arena_submission_interactive_attempts.c.judgment_id.in_(judgment_ids),
            ),
        ),
        (
            "output-checker attempts",
            await _count(
                session,
                arena_submission_output_checker_attempts,
                arena_submission_output_checker_attempts.c.judgment_id.in_(judgment_ids),
            ),
        ),
        ("test cases", await _count(session, arena_test_cases, arena_test_cases.c.problem_id == problem_id)),
        (
            "category links",
            await _count(session, arena_problem_category_map, arena_problem_category_map.c.problem_id == problem_id),
        ),
        ("solver rows", await _count(session, arena_problem_solvers, arena_problem_solvers.c.problem_id == problem_id)),
        ("tried rows", await _count(session, arena_problem_tried, arena_problem_tried.c.problem_id == problem_id)),
        (
            "favorites",
            await _count(session, arena_problem_favorites, arena_problem_favorites.c.problem_id == problem_id),
        ),
        ("rating rows", await _count(session, arena_problem_ratings, arena_problem_ratings.c.problem_id == problem_id)),
        (
            "rating history",
            await _count(
                session, arena_problem_rating_history, arena_problem_rating_history.c.problem_id == problem_id
            ),
        ),
        (
            "statistics",
            await _count(session, arena_problem_statistics, arena_problem_statistics.c.problem_id == problem_id),
        ),
        (
            "legacy set snapshots",
            await _count(
                session,
                arena_problem_set_problem_snapshots,
                arena_problem_set_problem_snapshots.c.problem_id == problem_id,
            ),
        ),
        (
            "historical memberships retained",
            await _count(
                session,
                arena_problem_set_membership_snapshots,
                arena_problem_set_membership_snapshots.c.problem_id == problem_id,
            ),
        ),
        (
            "historical results retained",
            await _count(
                session,
                arena_problem_set_result_snapshots,
                tuple_(
                    arena_problem_set_result_snapshots.c.problem_set_id,
                    arena_problem_set_result_snapshots.c.snapshot_problem_key,
                ).in_(membership_keys),
            ),
        ),
        (
            "historical verdict counts retained",
            await _count(
                session,
                arena_problem_set_verdict_count_snapshots,
                tuple_(
                    arena_problem_set_verdict_count_snapshots.c.problem_set_id,
                    arena_problem_set_verdict_count_snapshots.c.snapshot_problem_key,
                ).in_(membership_keys),
            ),
        ),
    )
    return ProblemLifecycleImpact(
        problem_id=problem.id,
        arena_number=problem.arena_number,
        title=problem.title,
        artifact_generation=problem.artifact_generation,
        enabled=problem.enabled,
        retired_at=problem.retired_at,
        submission_count=deletion_blockers.submission_count,
        judgment_count=judgment_count,
        nonterminal_judgment_count=nonterminal_judgment_count,
        ai_job_count=ai_job_count,
        nonterminal_ai_job_count=nonterminal_ai_job_count,
        validation_pending=validation_pending,
        dependent_counts=dependent_counts,
        sets=deletion_blockers.sets,
    )


async def _lock_problem(session: AsyncSession, problem_id: str) -> ArenaProblem:
    await lock_arena_derived_data(session)
    problem = await session.scalar(select(ArenaProblem).where(ArenaProblem.id == problem_id).with_for_update())
    if problem is None:
        raise ProblemLifecycleNotFoundError("Problem not found.")
    return problem


async def retire_problem(
    session: AsyncSession, problem_id: str, *, now: datetime | None = None
) -> ProblemLifecycleImpact:
    """Retire a problem while preserving its assignments and history."""
    problem = await _lock_problem(session, problem_id)
    if problem.retired_at is not None:
        raise ProblemLifecycleConflictError("Problem is already retired.")
    problem.enabled = False
    problem.retired_at = now or datetime.now(UTC)
    await bump_public_export_generation(session, "arena", problem_id)
    await session.flush()
    return await inspect_problem_impact(session, problem_id)


async def unretire_problem(session: AsyncSession, problem_id: str) -> ProblemLifecycleImpact:
    """Return a retired problem to disabled draft state."""
    problem = await _lock_problem(session, problem_id)
    if problem.retired_at is None:
        raise ProblemLifecycleConflictError("Problem is not retired.")
    problem.retired_at = None
    problem.enabled = False
    await bump_public_export_generation(session, "arena", problem_id)
    await session.flush()
    return await inspect_problem_impact(session, problem_id)


def _quarantine_testcases(problem_id: str, testcase_dir: Path) -> FileQuarantine:
    quarantine = FileQuarantine()
    target = get_problem_testcase_dir(problem_id, testcase_dir)
    quarantine_dir = testcase_dir.resolve() / f".noca-arena-problem-removal-{uuid.uuid4().hex}"
    try:
        quarantine.move(target, quarantine_dir)
    except Exception:
        quarantine.restore()
        raise
    return quarantine


def _utc(value: datetime) -> datetime:
    """Normalize database timestamps for comparisons in SQLite and PostgreSQL."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _materialize_closed_set_history(
    session: AsyncSession,
    impacts: tuple[ProblemSetImpact, ...],
    *,
    now: datetime,
) -> None:
    """Snapshot closed affected sets before a purge can remove their live rows."""
    from arena.services.arena_problem_set_snapshot_service import snapshot_problem_set

    for item in impacts:
        frozen_at = item.membership_frozen_at
        if frozen_at is None and item.deadline is not None and _utc(item.deadline) <= now:
            frozen_at = item.deadline
        if frozen_at is not None:
            await snapshot_problem_set(session, set_id=item.set_id, now=frozen_at)


async def prepare_draft_deletion(
    session: AsyncSession,
    problem_id: str,
    *,
    testcase_dir: Path,
) -> PreparedProblemRemoval:
    """Delete an unused disabled draft in the open transaction."""
    problem = await _lock_problem(session, problem_id)
    impact = await inspect_problem_impact(session, problem_id)
    if problem.enabled or problem.retired_at is not None:
        raise ProblemLifecycleConflictError("Only an unretired disabled draft can be deleted.")
    if impact.submission_count or impact.sets:
        blockers = ProblemDraftDeletionBlockers(
            submission_count=impact.submission_count,
            sets=impact.sets,
        )
        raise ProblemLifecycleConflictError(blockers.conflict_message)
    quarantine = _quarantine_testcases(problem_id, testcase_dir)
    try:
        await session.delete(problem)
        await session.flush()
    except Exception:
        quarantine.restore()
        raise
    return PreparedProblemRemoval(impact=impact, quarantine=quarantine)


async def prepare_admin_purge(
    session: AsyncSession,
    problem_id: str,
    *,
    testcase_dir: Path,
    expected_confirmation_token: str,
) -> PreparedProblemRemoval:
    """Prepare an exceptional permanent purge after revalidating impact."""
    await _lock_problem(session, problem_id)
    impact = await inspect_problem_impact(session, problem_id)
    if impact.confirmation_token != expected_confirmation_token:
        raise ProblemLifecycleConflictError("The problem impact changed. Review it again before purging.")
    if impact.nonterminal_judgment_count or impact.nonterminal_ai_job_count or impact.validation_pending:
        raise ProblemLifecycleConflictError(
            "Wait for judging, AI review, and validation work to finish before purging."
        )
    set_ids = [item.set_id for item in impact.sets]
    if set_ids:
        await session.execute(
            select(arena_problem_sets.c.id)
            .where(arena_problem_sets.c.id.in_(set_ids))
            .order_by(arena_problem_sets.c.id)
            .with_for_update()
        )
    await _materialize_closed_set_history(session, impact.sets, now=datetime.now(UTC))
    impact = await inspect_problem_impact(session, problem_id)
    user_ids = list(
        await session.scalars(
            select(arena_submissions.c.user_id)
            .where(arena_submissions.c.problem_id == problem_id)
            .distinct()
            .order_by(arena_submissions.c.user_id)
        )
    )
    for user_id in user_ids:
        await lock_arena_user(session, user_id)
    await session.execute(
        select(arena_submissions.c.id)
        .where(arena_submissions.c.problem_id == problem_id)
        .order_by(arena_submissions.c.id)
        .with_for_update()
    )
    submission_ids = select(arena_submissions.c.id).where(arena_submissions.c.problem_id == problem_id)
    await session.execute(
        select(arena_submission_judgments.c.id)
        .where(arena_submission_judgments.c.submission_id.in_(submission_ids))
        .order_by(arena_submission_judgments.c.id)
        .with_for_update()
    )
    quarantine = _quarantine_testcases(problem_id, testcase_dir)
    try:
        await session.execute(delete(arena_submissions).where(arena_submissions.c.problem_id == problem_id))
        await session.execute(update(arena_badge_cycle_state).values(last_reconciled_at=None))
        await session.execute(
            update(arena_problem_set_membership_snapshots)
            .where(arena_problem_set_membership_snapshots.c.problem_id == problem_id)
            .values(problem_id=None)
        )
        problem = await session.get(ArenaProblem, problem_id)
        if problem is None:
            raise ProblemLifecycleNotFoundError("Problem not found.")
        await session.delete(problem)
        await session.flush()
    except Exception:
        quarantine.restore()
        raise
    return PreparedProblemRemoval(impact=impact, quarantine=quarantine)
