#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""One student's attempts at one problem of a problem set, oldest first.

Backs the teacher's evolution page: every set-tied submission of the student
for the problem, each with its full source and, where it applies, a diff
against the previous attempt.

Three rules shape the sequence:

- **Every attempt is listed, once.** Attempts are submissions, so a
  byte-identical resubmission is its own entry, and a rejudge never adds one:
  each submission contributes its single active judgment.
- **The active judgment is chosen first, then inspected.** It is the most
  recent non-superseded judgment, with the judgment id breaking a timestamp
  tie. Filtering for finished judgments *before* choosing would resurrect a
  stale verdict while a rejudge is still running.
- **Only evaluated attempts are compared**, each with the previous evaluated
  one. An attempt whose active judgment is not ``DONE`` with a verdict --
  queued, running, failed, or absent -- is shown without a diff and is skipped
  when looking for a predecessor. An evaluated attempt too large to diff is
  still the predecessor of the next one; the comparison is reported as
  unavailable rather than silently reaching further back.

Functions take an explicit ``AsyncSession`` and never commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    _assert_teacher,
    _load_set_and_class,
)
from arena.services.source_evolution_diff import SourceBlock, SourceDiff, build_source_diff, plain_blocks
from shared.db_schema import languages as languages_table
from shared.db_schema.arena import (
    arena_problem_set_problems,
    arena_problems,
    arena_submission_teacher_feedback,
    arena_submissions,
)
from shared.enumerations import ArenaRole, JudgmentStatus
from shared.services.arena_query_helpers import single_active_arena_judgment_subquery


@dataclass(frozen=True)
class EvolutionAttempt:
    """One submission in a student's sequence of attempts at a problem.

    Attributes:
        number: 1-based position in the chronological sequence.
        submission_id: UUID of the ``arena_submissions`` row.
        submitted_at: When the submission was created.
        language_id: Registry key of the submission's language.
        language_name: Display name of the submission's language.
        previous_language_name: Language of the attempt right before this one
            when it differs, else None.
        verdict: Verdict of the active judgment when ``evaluated``, else None.
        evaluated: The active judgment is ``DONE`` and carries a verdict.
        has_feedback: The teacher left feedback on this submission.
        source_code: The stored source, untouched, for copying.
        blocks: The full source as numbered lines, interleaved with the lines
            removed since ``compared_to`` when a diff was made.
        diff: Comparison with ``compared_to``, or None when the attempt is not
            compared (not evaluated, or no earlier evaluated attempt).
        compared_to: The attempt this one is compared with, or None.
    """

    number: int
    submission_id: str
    submitted_at: datetime
    language_id: str
    language_name: str
    previous_language_name: str | None
    verdict: str | None
    evaluated: bool
    has_feedback: bool
    source_code: str
    blocks: tuple[SourceBlock, ...]
    diff: SourceDiff | None
    compared_to: EvolutionAttempt | None


@dataclass(frozen=True)
class SubmissionEvolution:
    """A student's attempts at one problem of a problem set.

    Attributes:
        problem_set_name: Name of the problem set.
        problem_id: UUID of the ``arena_problems`` row.
        arena_number: Public number of the problem.
        problem_title: Title of the problem.
        attempts: Every set-tied attempt, oldest first; empty when the student
            never submitted to this problem through the set.
    """

    problem_set_name: str
    problem_id: str
    arena_number: int
    problem_title: str
    attempts: tuple[EvolutionAttempt, ...]


def build_attempts(rows: list[Any]) -> tuple[EvolutionAttempt, ...]:
    """Number the attempts and compare each evaluated one with its predecessor.

    Args:
        rows: Submission rows in chronological order, each exposing ``id``,
            ``created_at``, ``source_code``, ``language_id``, ``language_name``,
            ``judgment_status``, ``final_verdict`` and ``has_feedback``.

    Returns:
        The attempts, one per distinct submission id, in the given order.
    """
    attempts: list[EvolutionAttempt] = []
    seen: set[str] = set()
    last_evaluated: EvolutionAttempt | None = None
    for row in rows:
        if row.id in seen:
            continue
        seen.add(row.id)
        evaluated = row.judgment_status == JudgmentStatus.DONE.value and row.final_verdict is not None
        compared_to = last_evaluated if evaluated else None
        diff = build_source_diff(compared_to.source_code, row.source_code) if compared_to else None
        previous = attempts[-1] if attempts else None
        attempt = EvolutionAttempt(
            number=len(attempts) + 1,
            submission_id=row.id,
            submitted_at=row.created_at,
            language_id=row.language_id,
            language_name=row.language_name,
            previous_language_name=(
                previous.language_name if previous and previous.language_id != row.language_id else None
            ),
            verdict=row.final_verdict if evaluated else None,
            evaluated=evaluated,
            has_feedback=bool(row.has_feedback),
            source_code=row.source_code,
            blocks=diff.blocks if diff else plain_blocks(row.source_code),
            diff=diff,
            compared_to=compared_to,
        )
        attempts.append(attempt)
        if evaluated:
            last_evaluated = attempt
    return tuple(attempts)


async def get_student_problem_evolution(
    session: AsyncSession,
    *,
    actor_id: str,
    actor_role: ArenaRole,
    class_id: str,
    set_id: str,
    user_id: str,
    problem_id: str,
) -> SubmissionEvolution:
    """Load a student's attempts at one problem of a problem set.

    Only submissions tied to this set, by this student, for this problem are
    read: a private submission to the same problem never appears.

    Args:
        session: Active database session (read-only, never commits).
        actor_id: ID of the requesting teacher or admin.
        actor_role: Role of the requesting user.
        class_id: UUID of the class named by the URL; the set must belong to it.
        set_id: UUID of the ``arena_problem_sets`` row.
        user_id: UUID of the student.
        problem_id: UUID of the ``arena_problems`` row; must be in the set.

    Returns:
        The problem's identification and the chronological attempts.

    Raises:
        ArenaProblemSetNotFoundError: When the set does not exist, does not
            belong to ``class_id``, or does not contain the problem.
        ArenaProblemSetPermissionError: When the actor is neither the class's
            teacher nor an admin.
    """
    problem_set, arena_class = await _load_set_and_class(session, set_id)
    # An admin, or a teacher of both classes, passes every permission check on
    # either class; only this comparison ties the set to the class in the URL.
    if problem_set.class_id != class_id:
        raise ArenaProblemSetNotFoundError("Problem set does not exist.")
    _assert_teacher(arena_class, actor_id=actor_id, actor_role=actor_role)

    problem = (
        await session.execute(
            select(arena_problems.c.arena_number, arena_problems.c.title)
            .select_from(
                arena_problem_set_problems.join(
                    arena_problems, arena_problem_set_problems.c.problem_id == arena_problems.c.id
                )
            )
            .where(
                arena_problem_set_problems.c.problem_set_id == set_id,
                arena_problem_set_problems.c.problem_id == problem_id,
            )
        )
    ).one_or_none()
    if problem is None:
        raise ArenaProblemSetNotFoundError("Problem is not in this problem set.")

    in_scope = and_(
        arena_submissions.c.user_id == user_id,
        arena_submissions.c.problem_id == problem_id,
        arena_submissions.c.problem_set_id == set_id,
    )
    # One row per submission even when two non-superseded judgments share a
    # timestamp; ``status`` is inspected only after the row is chosen.
    active = single_active_arena_judgment_subquery(select(arena_submissions.c.id).where(in_scope))
    rows = (
        await session.execute(
            select(
                arena_submissions.c.id,
                arena_submissions.c.created_at,
                arena_submissions.c.source_code,
                arena_submissions.c.language_id,
                languages_table.c.name.label("language_name"),
                active.c.status.label("judgment_status"),
                active.c.final_verdict,
                arena_submission_teacher_feedback.c.submission_id.is_not(None).label("has_feedback"),
            )
            .select_from(
                arena_submissions.join(languages_table, arena_submissions.c.language_id == languages_table.c.id)
                .outerjoin(active, active.c.submission_id == arena_submissions.c.id)
                .outerjoin(
                    arena_submission_teacher_feedback,
                    arena_submission_teacher_feedback.c.submission_id == arena_submissions.c.id,
                )
            )
            .where(in_scope)
            # The id is a random UUID: it makes equal timestamps order the same
            # way on every load, not in the order the submissions were sent.
            .order_by(arena_submissions.c.created_at, arena_submissions.c.id)
        )
    ).all()

    return SubmissionEvolution(
        problem_set_name=problem_set.name,
        problem_id=problem_id,
        arena_number=problem.arena_number,
        problem_title=problem.title,
        attempts=build_attempts(list(rows)),
    )
