#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Delete expired judge diagnostics history, one owner batch at a time (#358).

The history in ``judge_dispatches`` and ``judge_case_attempts`` only serves
operational diagnosis, so it is kept for a retention window and then deleted
without consolidation. Retention is decided per owner (a Contest judgment, an
Arena judgment, or a solution-test run), never per dispatch: deleting only the
old dispatches of a re-dispatched owner would leave a history with holes that
the #340 view would misread. An owner is eligible when all of these hold:

1. its most recent ``dispatched_at`` is before the cutoff;
2. its status is terminal (``DONE``, ``FAILED`` or ``SUPERSEDED``), so no
   queued, dispatched or still-judging run loses history it is producing;
3. it has no ``active`` dispatch carrying the owner's current
   ``attempt_token``. A terminal status alone does not stop every write:
   worker status transitions are fenced on the claim and a non-terminal
   status, but case-result and diagnostic inserts on the token only, so an
   attempt whose terminal owner still carries its token could keep adding
   rows. No route leaves a superseded owner claimed by a running attempt any
   more (#372). An ``active`` row with a stale token has lost the claim, so
   its fenced writes match nothing.

Owners that fail (2) or (3) forever, such as a run whose worker died while it
still held the claim, or an Arena judgment superseded while running before
#372, keep their few rows; that residue is bounded and left alone rather than
guessed at.

Concurrency. Each batch runs in one transaction that first takes a
transaction-scoped advisory lock per domain, so two replicas never prune the
same domain at once; a refused lock ends this replica's pass for the domain.
The owner rows are then locked ``FOR UPDATE SKIP LOCKED``, the same row lock
``open_judge_dispatch`` takes before inserting a dispatch, and eligibility is
checked again under it: a dispatch committed before the lock is seen by the
recheck, and one opened later waits for this commit. SQLite (the test suite)
has neither lock.

Case rows are deleted explicitly before their dispatches. PostgreSQL would
cascade them, but SQLite tests run without ``PRAGMA foreign_keys`` and the
explicit delete also yields the row count to log.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import ColumnElement, Table, delete, exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import (
    arena_submission_judgments,
    judge_case_attempts,
    judge_dispatches,
    problems,
    solution_test_runs,
    submission_judgments,
    submissions,
)
from shared.enumerations import TERMINAL_JUDGMENT_STATUSES, DispatchState

__all__ = ["OWNER_BATCH_SIZE", "PruneBatch", "RetentionDomain", "prune_expired_batch"]

#: Owners deleted per transaction; keeps each delete's locks short.
OWNER_BATCH_SIZE = 200

_LOCK = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))")


class RetentionDomain(StrEnum):
    """Which owner column of ``judge_dispatches`` a pruning pass covers."""

    CONTEST = "contest"
    ARENA = "arena"
    SOLUTION_TEST = "solution_test"


_OWNERS: dict[RetentionDomain, tuple[Table, str]] = {
    RetentionDomain.CONTEST: (submission_judgments, "submission_judgment_id"),
    RetentionDomain.ARENA: (arena_submission_judgments, "arena_judgment_id"),
    RetentionDomain.SOLUTION_TEST: (solution_test_runs, "solution_test_run_id"),
}


@dataclass(frozen=True)
class PruneBatch:
    """Outcome of one pruning batch.

    Attributes:
        candidates_examined: Eligible owners the batch's candidate query
            returned; fewer than the limit means the domain is exhausted.
        last_candidate: The largest candidate id, the cursor of the next batch.
        owners: Owners whose history was deleted.
        dispatches: Dispatch rows deleted.
        case_rows: Case-attempt rows deleted.
        contest_ids: Contests whose report generation must rotate after commit.
        lock_refused: Another replica holds this domain's pruning lock.
    """

    candidates_examined: int = 0
    last_candidate: str | None = None
    owners: int = 0
    dispatches: int = 0
    case_rows: int = 0
    contest_ids: tuple[str, ...] = ()
    lock_refused: bool = False


def _finished_without_live_claim(owner: Table, column: str) -> list[ColumnElement[bool]]:
    """Return rules (2) and (3): a terminal owner with no active dispatch holding its claim."""
    current_claim_active = exists().where(
        judge_dispatches.c[column] == owner.c.id,
        judge_dispatches.c.state == DispatchState.ACTIVE.value,
        judge_dispatches.c.attempt_token == owner.c.attempt_token,
    )
    return [owner.c.status.in_(sorted(TERMINAL_JUDGMENT_STATUSES)), ~current_claim_active]


def _eligible(owner: Table, column: str, cutoff: datetime) -> list[ColumnElement[bool]]:
    """Return every owner-row predicate of the retention rule, for a known set of owners."""
    latest = (
        select(func.max(judge_dispatches.c.dispatched_at))
        .where(judge_dispatches.c[column] == owner.c.id)
        .scalar_subquery()
    )
    return [latest < cutoff, *_finished_without_live_claim(owner, column)]


async def _lock_domain(session: AsyncSession, domain: RetentionDomain) -> bool:
    """Take this domain's transaction-scoped pruning lock; SQLite always grants it."""
    connection = await session.connection()
    if connection.dialect.name != "postgresql":
        return True
    key = f"noca:judge-diagnostics-retention:{domain.value}"
    return bool(await session.scalar(_LOCK, {"key": key}))


async def prune_expired_batch(
    session: AsyncSession,
    *,
    domain: RetentionDomain,
    cutoff: datetime,
    limit: int = OWNER_BATCH_SIZE,
    after: str | None = None,
) -> PruneBatch:
    """Delete the history of up to ``limit`` expired owners of one domain.

    Runs in the caller's transaction and does not commit; the caller commits,
    then rotates the report generation of ``contest_ids``.

    Args:
        session: Open session; its transaction holds every lock taken here.
        domain: The owner column to prune.
        cutoff: Owners whose latest dispatch is at or after it are kept.
        limit: Maximum candidates examined, and so owners deleted.
        after: Keyset cursor; only owner ids greater than it are examined.

    Returns:
        What the batch examined and deleted.
    """
    if not await _lock_domain(session, domain):
        return PruneBatch(lock_refused=True)
    owner, column = _OWNERS[domain]
    owner_column = judge_dispatches.c[column]
    # Driven from the history table, so the cost follows the retained history
    # rather than every judgment ever made (most of which have no history).
    expired_query = select(owner_column.label("owner_id")).where(owner_column.is_not(None))
    if after is not None:
        expired_query = expired_query.where(owner_column > after)
    expired = (
        expired_query.group_by(owner_column).having(func.max(judge_dispatches.c.dispatched_at) < cutoff).subquery()
    )
    candidate_query = (
        select(owner.c.id)
        .join(expired, expired.c.owner_id == owner.c.id)
        .where(*_finished_without_live_claim(owner, column))
        .order_by(owner.c.id)
        .limit(limit)
    )
    candidates = [str(row) for row in (await session.scalars(candidate_query)).all()]
    if not candidates:
        return PruneBatch()
    locked = (
        await session.scalars(
            select(owner.c.id).where(owner.c.id.in_(candidates)).order_by(owner.c.id).with_for_update(skip_locked=True)
        )
    ).all()
    eligible = (
        [
            str(row)
            for row in (
                await session.scalars(
                    select(owner.c.id).where(owner.c.id.in_(locked), *_eligible(owner, column, cutoff))
                )
            ).all()
        ]
        if locked
        else []
    )
    examined = PruneBatch(candidates_examined=len(candidates), last_candidate=candidates[-1])
    if not eligible:
        return examined
    contest_ids: tuple[str, ...] = ()
    if domain is RetentionDomain.CONTEST:
        contest_ids = tuple(
            sorted(
                str(contest_id)
                for contest_id in (
                    await session.scalars(
                        select(problems.c.contest_id)
                        .distinct()
                        .join(submissions, submissions.c.problem_id == problems.c.id)
                        .join(submission_judgments, submission_judgments.c.submission_id == submissions.c.id)
                        .where(submission_judgments.c.id.in_(eligible))
                    )
                ).all()
                if contest_id is not None
            )
        )
    dispatch_ids = select(judge_dispatches.c.id).where(owner_column.in_(eligible))
    cases = await session.execute(
        delete(judge_case_attempts).where(judge_case_attempts.c.dispatch_id.in_(dispatch_ids))
    )
    dispatches = await session.execute(delete(judge_dispatches).where(owner_column.in_(eligible)))
    return PruneBatch(
        candidates_examined=examined.candidates_examined,
        last_candidate=examined.last_candidate,
        owners=len(eligible),
        dispatches=int(dispatches.rowcount or 0),  # type: ignore[attr-defined]
        case_rows=int(cases.rowcount or 0),  # type: ignore[attr-defined]
        contest_ids=contest_ids,
    )
