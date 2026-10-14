#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Administrator-only reopening of a closed Arena problem set.

Closing a set freezes it in five snapshot tables and stamps
``arena_problem_sets.membership_frozen_at`` plus
``arena_problem_sets.verdict_counts_frozen_at``. Extending the deadline alone would
leave reports reading that frozen history while the set accepts new submissions,
so reopening discards the snapshots, clears the freeze, and stores the new
deadline in one transaction. The next closure snapshots the then-current state.

The similarity analysis of the closure is derived from the same frozen state,
so its run and pairs are discarded in that transaction too, and
``closure_generation`` is incremented: a result still being computed for the
old closure can then never be published for the next one.

The function takes an explicit ``AsyncSession`` and never commits; the caller
owns the transaction boundary and writes the audit row on the same session.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_classes import ArenaClass
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
    ArenaProblemSetValidationError,
    _as_utc,
    _assert_within_class_period,
)
from shared.db_schema.arena import (
    arena_badge_cycle_state,
    arena_problem_set_membership_snapshots,
    arena_problem_set_problem_snapshots,
    arena_problem_set_problems,
    arena_problem_set_result_snapshots,
    arena_problem_set_user_snapshots,
    arena_problem_set_verdict_count_snapshots,
    arena_problem_sets,
    arena_similarity_pairs,
    arena_similarity_runs,
)
from shared.enumerations import ArenaRole
from shared.services.arena_account_lifecycle import lock_arena_derived_data

# Delete order: children before the rows they describe. The similarity pairs
# hang off both their run and the membership rows, so they go first.
_SNAPSHOT_TABLES = (
    ("similarity_pairs", arena_similarity_pairs),
    ("similarity_run", arena_similarity_runs),
    ("verdict_counts", arena_problem_set_verdict_count_snapshots),
    ("result", arena_problem_set_result_snapshots),
    ("problem", arena_problem_set_problem_snapshots),
    ("user", arena_problem_set_user_snapshots),
    ("membership", arena_problem_set_membership_snapshots),
)


@dataclass(frozen=True)
class ReopenResult:
    """What a reopening changed, for auditing and user feedback."""

    set_id: str
    previous_deadline: datetime | None
    new_deadline: datetime
    previous_frozen_at: datetime | None
    discarded: dict[str, int]


async def _count_unrecoverable_problems(session: AsyncSession, set_id: str) -> int:
    """Count snapshotted problems that no longer have a live member row.

    A purged problem leaves its snapshot behind with ``problem_id`` NULL while its
    submissions are deleted, so the next closure could not rebuild that history.
    """
    live_member = (
        select(arena_problem_set_problems.c.problem_id)
        .where(
            arena_problem_set_problems.c.problem_set_id == set_id,
            arena_problem_set_problems.c.problem_id == arena_problem_set_membership_snapshots.c.problem_id,
        )
        .exists()
    )
    return int(
        await session.scalar(
            select(func.count())
            .select_from(arena_problem_set_membership_snapshots)
            .where(arena_problem_set_membership_snapshots.c.problem_set_id == set_id, ~live_member)
        )
        or 0
    )


async def reopen_problem_set(
    session: AsyncSession,
    *,
    actor_id: str,
    actor_role: ArenaRole,
    set_id: str,
    new_deadline: datetime,
    now: datetime,
) -> ReopenResult:
    """Reopen a closed problem set with a new future deadline (administrators only).

    Takes the derived-data lock before the set row lock, the same order used by
    the snapshot writer and the problem purge, so a concurrent snapshot cannot
    re-freeze the set between the discard and the new deadline.

    Args:
        session: Active async session; the caller commits or rolls back.
        actor_id: Acting user id, kept for symmetry with the other set services.
        actor_role: Role of the acting user; must be ``ARENA_ADMIN``.
        set_id: Problem set to reopen.
        new_deadline: New closing time; must be in the future.
        now: Current time.

    Returns:
        ReopenResult: Previous and new deadline, previous freeze, and discarded row counts.

    Raises:
        ArenaProblemSetPermissionError: When the actor is not an administrator.
        ArenaProblemSetNotFoundError: When the set does not exist.
        ArenaProblemSetValidationError: When the set is open, the date is invalid, or
            frozen history refers to purged problems.
    """
    del actor_id
    if actor_role != ArenaRole.ARENA_ADMIN:
        raise ArenaProblemSetPermissionError("Only an administrator can reopen a closed problem set.")
    await lock_arena_derived_data(session)
    row = (
        await session.execute(
            select(
                arena_problem_sets.c.class_id,
                arena_problem_sets.c.starts_on,
                arena_problem_sets.c.deadline,
                arena_problem_sets.c.membership_frozen_at,
            )
            .where(arena_problem_sets.c.id == set_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise ArenaProblemSetNotFoundError("Problem set does not exist.")

    now_utc = _as_utc(now)
    deadline_utc = _as_utc(new_deadline)
    elapsed = row.deadline is not None and _as_utc(row.deadline) <= now_utc
    if row.membership_frozen_at is None and not elapsed:
        raise ArenaProblemSetValidationError("Only a closed problem set can be reopened.")
    if deadline_utc <= now_utc:
        raise ArenaProblemSetValidationError("The new deadline must be in the future.")
    if row.starts_on is not None and deadline_utc <= _as_utc(row.starts_on):
        raise ArenaProblemSetValidationError("Deadline must be after the start date.")
    arena_class = await session.get(ArenaClass, row.class_id)
    if arena_class is None:  # pragma: no cover - FK guarantees presence
        raise ArenaProblemSetNotFoundError("Problem set does not exist.")
    _assert_within_class_period(arena_class, None, deadline_utc)

    if unrecoverable := await _count_unrecoverable_problems(session, set_id):
        raise ArenaProblemSetValidationError(
            f"Cannot reopen: {unrecoverable} problem(s) in the frozen history were purged, "
            "so their results could not be rebuilt at the next closure."
        )

    discarded: dict[str, int] = {}
    for name, table in _SNAPSHOT_TABLES:
        result = await session.execute(delete(table).where(table.c.problem_set_id == set_id))
        discarded[name] = int(result.rowcount or 0)  # type: ignore[attr-defined]
    await session.execute(
        update(arena_problem_sets)
        .where(arena_problem_sets.c.id == set_id)
        .values(
            deadline=deadline_utc,
            membership_frozen_at=None,
            verdict_counts_frozen_at=None,
            closure_generation=arena_problem_sets.c.closure_generation + 1,
            updated_at=now_utc,
        )
    )
    # ALMOST_LATE depends on the deadline; the incremental pass never revokes badges.
    await session.execute(update(arena_badge_cycle_state).values(last_reconciled_at=None))
    await session.flush()
    return ReopenResult(
        set_id=set_id,
        previous_deadline=row.deadline,
        new_deadline=deadline_utc,
        previous_frozen_at=row.membership_frozen_at,
        discarded=discarded,
    )
