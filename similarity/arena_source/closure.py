#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The closure of an Arena problem set, as the similarity source sees it.

A set is analysed once per closure. A closure is identified by three things
read from the database, never by "the deadline has passed" alone:

  - ``closure_generation``, which reopening increments, so two closures of one
    set differ even when the set is empty or freezes again at the same instant;
  - ``membership_frozen_at``, the freeze instant;
  - the frozen composition: every membership snapshot row and whether its
    problem still exists. Purging a problem changes it.

A set is ready when the snapshot writer has nothing left to do for it: it is
frozen and either has membership history or has no live membership to record.
That is the exact complement of ``snapshot_due_problem_sets``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from shared.db_schema.arena import (
    arena_problem_set_membership_snapshots,
    arena_problem_set_problems,
    arena_problem_sets,
    arena_similarity_runs,
    arena_submissions,
)

_SEPARATOR = "\x1f"


def as_utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC instant; a naive one is taken as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class FrozenProblem:
    """One problem of a set's frozen composition.

    Attributes:
        key: The historical problem key, kept after the problem is purged.
        problem_id: The live problem, or None once it was purged. A purged
            problem is unavailable: it has no submissions and no pairs, which is
            not the same as pairs with a score of zero.
    """

    key: str
    problem_id: str | None


@dataclass(frozen=True, slots=True)
class Closure:
    """The state a set was closed in.

    Attributes:
        problem_set_id: The set.
        closure_generation: How many times the set had been reopened.
        membership_frozen_at: When its membership froze.
        composition: Its frozen problems, ordered by key.
    """

    problem_set_id: str
    closure_generation: int
    membership_frozen_at: datetime
    composition: tuple[FrozenProblem, ...]

    @property
    def available_problem_ids(self) -> frozenset[str]:
        """The frozen problems that still exist."""
        return frozenset(problem.problem_id for problem in self.composition if problem.problem_id is not None)

    @property
    def identity(self) -> str:
        """A string equal for two reads exactly when they saw the same closure."""
        digest = hashlib.sha256()
        for problem in self.composition:
            digest.update(f"{problem.key}{_SEPARATOR}{problem.problem_id or ''}\n".encode())
        frozen = as_utc(self.membership_frozen_at).isoformat(timespec="microseconds")
        return f"{self.closure_generation}:{frozen}:{digest.hexdigest()}"


def _has_history() -> ColumnElement[bool]:
    return (
        select(arena_problem_set_membership_snapshots.c.problem_set_id)
        .where(arena_problem_set_membership_snapshots.c.problem_set_id == arena_problem_sets.c.id)
        .exists()
    )


def _has_live_membership() -> ColumnElement[bool]:
    return (
        select(arena_problem_set_problems.c.problem_set_id)
        .where(arena_problem_set_problems.c.problem_set_id == arena_problem_sets.c.id)
        .exists()
    )


def closed_and_snapshotted(now: datetime) -> ColumnElement[bool]:
    """Build the predicate of a set whose closure is final and recorded.

    Args:
        now: The current instant.

    Returns:
        A condition over ``arena_problem_sets``: deadline elapsed, membership
        frozen, and nothing left for the snapshot writer to record.
    """
    return and_(
        arena_problem_sets.c.deadline.is_not(None),
        arena_problem_sets.c.deadline <= now,
        arena_problem_sets.c.membership_frozen_at.is_not(None),
        _has_history() | ~_has_live_membership(),
    )


def has_no_run() -> ColumnElement[bool]:
    """Build the predicate of a set with no published analysis, completed or failed."""
    return ~(
        select(arena_similarity_runs.c.problem_set_id)
        .where(arena_similarity_runs.c.problem_set_id == arena_problem_sets.c.id)
        .exists()
    )


async def read_closure(
    connection: AsyncConnection, problem_set_id: str, *, now: datetime, lock: bool = False
) -> Closure | None:
    """Read the current closure of a set.

    Args:
        connection: Connection running the caller's transaction.
        problem_set_id: The set to read.
        now: The current instant.
        lock: Lock the set row until the transaction ends. The caller must
            already hold the derived-data lock.

    Returns:
        The closure, or None when the set does not exist, is open, or its
        snapshot is not recorded yet.
    """
    statement = select(arena_problem_sets.c.closure_generation, arena_problem_sets.c.membership_frozen_at).where(
        arena_problem_sets.c.id == problem_set_id, closed_and_snapshotted(now)
    )
    if lock:
        statement = statement.with_for_update(of=arena_problem_sets)
    row = (await connection.execute(statement)).one_or_none()
    if row is None:
        return None
    members = await connection.execute(
        select(
            arena_problem_set_membership_snapshots.c.snapshot_problem_key,
            arena_problem_set_membership_snapshots.c.problem_id,
        )
        .where(arena_problem_set_membership_snapshots.c.problem_set_id == problem_set_id)
        .order_by(arena_problem_set_membership_snapshots.c.snapshot_problem_key)
    )
    return Closure(
        problem_set_id=problem_set_id,
        closure_generation=int(row.closure_generation),
        membership_frozen_at=as_utc(row.membership_frozen_at),
        composition=tuple(FrozenProblem(key=key, problem_id=problem_id) for key, problem_id in members),
    )


@dataclass(frozen=True, slots=True)
class OriginRow:
    """The identity of one submission an analysis was computed from."""

    submission_id: str
    user_id: str
    problem_id: str
    language_id: str
    source_hash: str


def origin_digest(rows: list[OriginRow]) -> str:
    """Summarise the submissions of an analysis so a later read can be compared.

    Args:
        rows: The submissions, in any order.

    Returns:
        A digest that changes when a submission is added, removed or altered.
    """
    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda item: item.submission_id):
        fields = (row.submission_id, row.user_id, row.problem_id, row.language_id, row.source_hash)
        digest.update((_SEPARATOR.join(fields) + "\n").encode())
    return digest.hexdigest()


async def read_origins(connection: AsyncConnection, closure: Closure) -> list[OriginRow]:
    """Read the identity of every submission that belongs to a closure's analysis.

    A submission belongs when it is tied to the set and answers a frozen problem
    that still exists. Private submissions, submissions tied to another set and
    submissions to a problem outside the frozen composition do not. Neither the
    verdict nor the submitter's enrolment is consulted.

    Args:
        connection: Connection running the caller's transaction.
        closure: The closure to read for.

    Returns:
        The submissions, ordered by id.
    """
    problem_ids = sorted(closure.available_problem_ids)
    if not problem_ids:
        return []
    rows = await connection.execute(
        select(
            arena_submissions.c.id,
            arena_submissions.c.user_id,
            arena_submissions.c.problem_id,
            arena_submissions.c.language_id,
            arena_submissions.c.source_hash,
        )
        .where(
            arena_submissions.c.problem_set_id == closure.problem_set_id,
            arena_submissions.c.problem_id.in_(problem_ids),
        )
        .order_by(arena_submissions.c.id)
    )
    return [OriginRow(*row) for row in rows]
