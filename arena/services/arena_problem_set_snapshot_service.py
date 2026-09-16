#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Service for freezing and reading Arena problem-set rating snapshots.

After a problem set's deadline passes, :func:`snapshot_problem_set` freezes, per
user who submitted anything to the set, the sum of the *current* ratings of the
problems they got AC on. Self-contained membership and result tables retain the
problem list and best verdicts even if a live problem is later purged. The first
successful run is immutable; later runs return the captured user count.

All functions take an explicit ``AsyncSession`` and never commit; the caller owns
the transaction boundary (``session.flush()`` is used internally).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_problem_set_service import (
    ArenaProblemSetValidationError,
    _assert_teacher,
    _load_set_and_class,
)
from shared.db_schema.arena import (
    arena_problem_set_result_snapshots,
    arena_problem_set_user_snapshots,
    arena_users,
)
from shared.enumerations import ArenaRole, Verdict
from shared.services.arena_problem_set_snapshots import ProblemSetSnapshotError
from shared.services.arena_problem_set_snapshots import snapshot_problem_set as write_problem_set_snapshot


@dataclass(frozen=True)
class SnapshotUserTotal:
    """A user's frozen total rating for a problem set."""

    user_id: str
    user_name: str
    total_rating: int


@dataclass(frozen=True)
class SnapshotProblemRating:
    """A user's frozen rating for one AC'd problem in a problem set."""

    user_id: str
    user_name: str
    problem_id: str
    rating: int


async def snapshot_problem_set(session: AsyncSession, *, set_id: str, now: datetime) -> int:
    """Freeze the membership and rating snapshot for a problem set.

    For every user with a set-tied submission, inserts a per-user total (sum of
    current ratings of the problems they got AC on, 0 if none) and one per-problem
    row for each such AC'd problem. It also stores every member problem's number
    and title and every submitting user's best verdict per member problem.

    Args:
        session: Active async database session (caller commits).
        set_id: Problem set UUID.
        now: Snapshot timestamp.

    Returns:
        The number of users captured in the snapshot.

    Raises:
        ArenaProblemSetValidationError: When the set has no deadline.
    """
    await _load_set_and_class(session, set_id)
    try:
        return await write_problem_set_snapshot(session, set_id=set_id, now=now)
    except ProblemSetSnapshotError as exc:
        raise ArenaProblemSetValidationError(str(exc)) from exc


async def list_snapshot_user_totals(
    session: AsyncSession, *, actor_id: str, actor_role: ArenaRole, set_id: str
) -> list[SnapshotUserTotal]:
    """Read the per-user frozen totals for a set (assigned teacher/admin)."""
    _problem_set, arena_class = await _load_set_and_class(session, set_id)
    _assert_teacher(arena_class, actor_id=actor_id, actor_role=actor_role)
    rows = await session.execute(
        select(
            arena_problem_set_user_snapshots.c.user_id,
            arena_users.c.nome.label("user_name"),
            arena_problem_set_user_snapshots.c.total_rating,
        )
        .select_from(
            arena_problem_set_user_snapshots.join(
                arena_users, arena_problem_set_user_snapshots.c.user_id == arena_users.c.id
            )
        )
        .where(arena_problem_set_user_snapshots.c.problem_set_id == set_id)
        .order_by(arena_problem_set_user_snapshots.c.total_rating.desc())
    )
    return [SnapshotUserTotal(user_id=r.user_id, user_name=r.user_name, total_rating=r.total_rating) for r in rows]


async def list_snapshot_ratings(
    session: AsyncSession, *, actor_id: str, actor_role: ArenaRole, set_id: str
) -> list[SnapshotProblemRating]:
    """Read the per (user, problem) frozen AC ratings for a set (assigned teacher/admin)."""
    _problem_set, arena_class = await _load_set_and_class(session, set_id)
    _assert_teacher(arena_class, actor_id=actor_id, actor_role=actor_role)
    rows = await session.execute(
        select(
            arena_problem_set_result_snapshots.c.user_id,
            arena_users.c.nome.label("user_name"),
            arena_problem_set_result_snapshots.c.snapshot_problem_key.label("problem_id"),
            arena_problem_set_result_snapshots.c.rating,
        )
        .select_from(
            arena_problem_set_result_snapshots.join(
                arena_users, arena_problem_set_result_snapshots.c.user_id == arena_users.c.id
            )
        )
        .where(
            arena_problem_set_result_snapshots.c.problem_set_id == set_id,
            arena_problem_set_result_snapshots.c.best_verdict == Verdict.AC.value,
        )
        .order_by(arena_users.c.nome, arena_problem_set_result_snapshots.c.snapshot_problem_key)
    )
    return [
        SnapshotProblemRating(
            user_id=r.user_id,
            user_name=r.user_name,
            problem_id=r.problem_id,
            rating=r.rating,
        )
        for r in rows
    ]
