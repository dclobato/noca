#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Write immutable Arena problem-set membership and result snapshots."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import (
    arena_problem_ratings,
    arena_problem_set_membership_snapshots,
    arena_problem_set_problem_snapshots,
    arena_problem_set_problems,
    arena_problem_set_result_snapshots,
    arena_problem_set_user_snapshots,
    arena_problem_sets,
    arena_problems,
    arena_submission_judgments,
    arena_submissions,
)
from shared.enumerations import VERDICT_PRIORITY, Verdict
from shared.services.arena_account_lifecycle import lock_arena_derived_data
from shared.services.arena_query_helpers import active_arena_judgment_subquery

_VERDICT_RANK = {verdict.value: index for index, verdict in enumerate(VERDICT_PRIORITY)}


class ProblemSetSnapshotError(ValueError):
    """Raised when a problem set cannot be snapshotted."""


def _best_verdict(verdicts: list[str | None]) -> str | None:
    """Return the strongest terminal verdict in a submission history."""
    known = [verdict for verdict in verdicts if verdict in _VERDICT_RANK]
    return max(known, key=_VERDICT_RANK.__getitem__) if known else None


async def _set_tied_verdicts(session: AsyncSession, set_id: str) -> dict[tuple[str, str], list[str | None]]:
    """Return active verdicts keyed by ``(user_id, problem_id)``."""
    active_judgment = active_arena_judgment_subquery()
    rows = await session.execute(
        select(
            arena_submissions.c.user_id,
            arena_submissions.c.problem_id,
            arena_submission_judgments.c.final_verdict,
        )
        .select_from(
            arena_submissions.join(
                arena_problem_set_problems,
                and_(
                    arena_problem_set_problems.c.problem_set_id == arena_submissions.c.problem_set_id,
                    arena_problem_set_problems.c.problem_id == arena_submissions.c.problem_id,
                ),
            )
            .outerjoin(
                active_judgment,
                active_judgment.c.submission_id == arena_submissions.c.id,
            )
            .outerjoin(
                arena_submission_judgments,
                and_(
                    arena_submission_judgments.c.submission_id == arena_submissions.c.id,
                    arena_submission_judgments.c.created_at == active_judgment.c.max_created_at,
                ),
            )
        )
        .where(arena_submissions.c.problem_set_id == set_id)
    )
    grouped: dict[tuple[str, str], list[str | None]] = {}
    for row in rows:
        grouped.setdefault((row.user_id, row.problem_id), []).append(row.final_verdict)
    return grouped


async def snapshot_problem_set(session: AsyncSession, *, set_id: str, now: datetime) -> int:
    """Freeze one set's membership, verdicts, and accepted-problem ratings."""
    await lock_arena_derived_data(session)
    problem_set = (
        await session.execute(
            select(
                arena_problem_sets.c.id,
                arena_problem_sets.c.deadline,
                arena_problem_sets.c.membership_frozen_at,
            )
            .where(arena_problem_sets.c.id == set_id)
            .with_for_update()
        )
    ).one_or_none()
    if problem_set is None:
        raise ProblemSetSnapshotError("Problem set does not exist.")

    existing_history = int(
        await session.scalar(
            select(func.count())
            .select_from(arena_problem_set_membership_snapshots)
            .where(arena_problem_set_membership_snapshots.c.problem_set_id == set_id)
        )
        or 0
    )
    if problem_set.membership_frozen_at is not None and existing_history:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(arena_problem_set_user_snapshots)
                .where(arena_problem_set_user_snapshots.c.problem_set_id == set_id)
            )
            or 0
        )
    if problem_set.deadline is None:
        raise ProblemSetSnapshotError("Cannot snapshot a problem set without a deadline.")

    await session.execute(
        arena_problem_sets.update().where(arena_problem_sets.c.id == set_id).values(membership_frozen_at=now)
    )
    await session.execute(
        delete(arena_problem_set_user_snapshots).where(arena_problem_set_user_snapshots.c.problem_set_id == set_id)
    )
    await session.execute(
        delete(arena_problem_set_problem_snapshots).where(
            arena_problem_set_problem_snapshots.c.problem_set_id == set_id
        )
    )
    await session.execute(
        delete(arena_problem_set_membership_snapshots).where(
            arena_problem_set_membership_snapshots.c.problem_set_id == set_id
        )
    )

    problem_rows = list(
        await session.execute(
            select(
                arena_problems.c.id,
                arena_problems.c.arena_number,
                arena_problems.c.title,
                arena_problem_ratings.c.rating,
            )
            .select_from(
                arena_problem_set_problems.join(
                    arena_problems,
                    arena_problem_set_problems.c.problem_id == arena_problems.c.id,
                ).outerjoin(
                    arena_problem_ratings,
                    arena_problem_ratings.c.problem_id == arena_problems.c.id,
                )
            )
            .where(arena_problem_set_problems.c.problem_set_id == set_id)
            .order_by(arena_problems.c.arena_number)
        )
    )
    problem_ids = {row.id for row in problem_rows}
    ratings = {row.id: int(row.rating or 0) for row in problem_rows}
    verdicts = await _set_tied_verdicts(session, set_id)

    if problem_rows:
        await session.execute(
            arena_problem_set_membership_snapshots.insert(),
            [
                {
                    "problem_set_id": set_id,
                    "snapshot_problem_key": row.id,
                    "problem_id": row.id,
                    "arena_number": row.arena_number,
                    "title": row.title,
                    "snapshot_at": now,
                }
                for row in problem_rows
            ],
        )

    users = {user_id for user_id, _problem_id in verdicts}
    for user_id in sorted(users):
        best_by_problem = {
            problem_id: _best_verdict(verdicts.get((user_id, problem_id), [])) for problem_id in problem_ids
        }
        accepted = [problem_id for problem_id, verdict in best_by_problem.items() if verdict == Verdict.AC.value]
        await session.execute(
            arena_problem_set_user_snapshots.insert().values(
                problem_set_id=set_id,
                user_id=user_id,
                total_rating=sum(ratings[problem_id] for problem_id in accepted),
                snapshot_at=now,
            )
        )
        if accepted:
            await session.execute(
                arena_problem_set_problem_snapshots.insert(),
                [
                    {
                        "problem_set_id": set_id,
                        "user_id": user_id,
                        "problem_id": problem_id,
                        "rating": ratings[problem_id],
                    }
                    for problem_id in accepted
                ],
            )
        if problem_ids:
            await session.execute(
                arena_problem_set_result_snapshots.insert(),
                [
                    {
                        "problem_set_id": set_id,
                        "user_id": user_id,
                        "snapshot_problem_key": problem_id,
                        "best_verdict": best_by_problem[problem_id],
                        "rating": ratings[problem_id] if best_by_problem[problem_id] == Verdict.AC.value else None,
                    }
                    for problem_id in sorted(problem_ids)
                ],
            )
    await session.flush()
    return len(users)


async def snapshot_due_problem_sets(session: AsyncSession, *, now: datetime) -> int:
    """Snapshot every elapsed set whose durable membership is still missing."""
    await lock_arena_derived_data(session)
    has_history = (
        select(arena_problem_set_membership_snapshots.c.problem_set_id)
        .where(arena_problem_set_membership_snapshots.c.problem_set_id == arena_problem_sets.c.id)
        .exists()
    )
    has_live_membership = (
        select(arena_problem_set_problems.c.problem_set_id)
        .where(arena_problem_set_problems.c.problem_set_id == arena_problem_sets.c.id)
        .exists()
    )
    rows = list(
        await session.execute(
            select(arena_problem_sets.c.id, arena_problem_sets.c.deadline)
            .where(
                arena_problem_sets.c.deadline.is_not(None),
                arena_problem_sets.c.deadline <= now,
                ~has_history,
                (arena_problem_sets.c.membership_frozen_at.is_(None) | has_live_membership),
            )
            .order_by(arena_problem_sets.c.id)
        )
    )
    for row in rows:
        deadline = row.deadline
        if deadline is None:  # SQL predicate above narrows this at runtime.
            continue
        await snapshot_problem_set(session, set_id=row.id, now=deadline)
    return len(rows)
