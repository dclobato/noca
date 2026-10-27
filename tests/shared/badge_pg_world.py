#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL-safe builders and probes for the paged badge cycle's tests (#323).

The suite's builders target SQLite (``INSERT OR IGNORE``, sets without a class
row). These insert the same shapes with every foreign key satisfied, so they run
on the committed private schema of ``badge_committed_schema``. Every probe opens
its own connection, so it sees only what the cycle has committed.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shared.db_schema.arena import (
    arena_badge_cycle_state,
    arena_class_memberships,
    arena_classes,
    arena_notifications,
    arena_problem_set_problems,
    arena_problem_sets,
    arena_problem_solvers,
    arena_submission_judgments,
    arena_submissions,
    arena_user_badges,
    arena_user_ratings,
)
from shared.enumerations import ArenaBadge, ArenaClassMembershipStatus, JudgmentStatus, Verdict
from shared.services.arena_badges import compute_badge_awards
from tests.shared.test_arena_new_badges_service import _new_problem, _new_user

__all__ = [
    "assert_single_pass_changes_nothing",
    "badge_rows",
    "count",
    "cycle_state",
    "hold_badge",
    "new_problem",
    "new_set",
    "new_user",
    "notification_badges",
    "notifications",
    "rejudge",
    "semantic_state",
    "set_membership",
    "submit",
]

new_user = _new_user
new_problem = _new_problem


async def submit(
    session: AsyncSession,
    user_id: str,
    problem_id: str,
    when: datetime,
    verdict: Verdict = Verdict.AC,
    *,
    problem_set_id: str | None = None,
) -> str:
    """Insert a submission with one DONE judgment; an AC also records the solver. Return its id."""
    submission_id = str(uuid.uuid4())
    await session.execute(
        arena_submissions.insert().values(
            id=submission_id,
            user_id=user_id,
            problem_id=problem_id,
            language_id="gcc-c17",
            source_code="int main(){}",
            source_hash=submission_id,
            source_size_bytes=12,
            problem_set_id=problem_set_id,
            created_at=when,
        )
    )
    await session.execute(
        arena_submission_judgments.insert().values(
            id=str(uuid.uuid4()),
            submission_id=submission_id,
            status=JudgmentStatus.DONE.value,
            autojudge_verdict=verdict.value,
            final_verdict=verdict.value,
            finished_at=when,
            created_at=when,
        )
    )
    if verdict == Verdict.AC:
        await session.execute(
            pg_insert(arena_problem_solvers)
            .values(problem_id=problem_id, user_id=user_id, solved_at=when)
            .on_conflict_do_nothing()
        )
    return submission_id


async def rejudge(session: AsyncSession, submission_id: str, verdict: Verdict) -> None:
    """Change the final verdict of a submission's judgment."""
    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id == submission_id)
        .values(final_verdict=verdict.value, autojudge_verdict=verdict.value)
    )


async def new_set(
    session: AsyncSession,
    owner_id: str,
    problems: list[str],
    *,
    starts_on: datetime,
    deadline: datetime,
    members: list[str],
) -> tuple[str, str]:
    """Create a class owned by ``owner_id`` with one set of ``problems``; return (class id, set id)."""
    class_id, set_id = str(uuid.uuid4()), str(uuid.uuid4())
    await session.execute(
        arena_classes.insert().values(
            id=class_id,
            name="Badge Class",
            teacher_id=owner_id,
            starts_on=date(2026, 1, 1),
            finishes_on=date(2026, 12, 31),
        )
    )
    await session.execute(
        arena_problem_sets.insert().values(
            id=set_id, class_id=class_id, name="Badge Set", starts_on=starts_on, deadline=deadline
        )
    )
    for problem_id in problems:
        await session.execute(arena_problem_set_problems.insert().values(problem_set_id=set_id, problem_id=problem_id))
    for user_id in members:
        await set_membership(session, class_id, user_id, ArenaClassMembershipStatus.ACTIVE, on=starts_on.date())
    return class_id, set_id


async def set_membership(
    session: AsyncSession, class_id: str, user_id: str, status: ArenaClassMembershipStatus, *, on: date
) -> None:
    """Record a membership status for ``user_id`` in ``class_id`` effective on ``on``."""
    await session.execute(
        arena_class_memberships.insert().values(class_id=class_id, user_id=user_id, event_date=on, status=status.value)
    )


async def hold_badge(
    session: AsyncSession, user_id: str, badge: ArenaBadge, submission_id: str, *, awarded_at: datetime
) -> str:
    """Put a badge in the ledger directly, as an earlier pass would have; return its row id."""
    row_id = str(uuid.uuid4())
    await session.execute(
        arena_user_badges.insert().values(
            id=row_id, user_id=user_id, badge=badge.value, submission_id=submission_id, awarded_at=awarded_at
        )
    )
    return row_id


async def badge_rows(engine: AsyncEngine, user_id: str) -> dict[ArenaBadge, dict[str, Any]]:
    """Return a user's committed ledger rows by badge."""
    async with AsyncSession(engine) as session:
        rows = await session.execute(select(arena_user_badges).where(arena_user_badges.c.user_id == user_id))
        return {ArenaBadge(row["badge"]): dict(row) for row in rows.mappings()}


async def notifications(engine: AsyncEngine) -> Counter[str]:
    """Return the committed notifications per user."""
    async with AsyncSession(engine) as session:
        return Counter((await session.execute(select(arena_notifications.c.user_id))).scalars())


async def notification_badges(engine: AsyncEngine, user_id: str) -> list[list[str]]:
    """Return the badges each of a user's committed notifications announces, oldest first."""
    async with AsyncSession(engine) as session:
        rows = await session.execute(
            select(arena_notifications.c.context)
            .where(arena_notifications.c.user_id == user_id)
            .order_by(arena_notifications.c.created_at)
        )
        return [list(context["badges"]) for context in rows.scalars()]


async def cycle_state(engine: AsyncEngine) -> dict[str, Any]:
    """Return the committed cycle-state row."""
    async with AsyncSession(engine) as session:
        return dict((await session.execute(select(arena_badge_cycle_state))).mappings().one())


async def count(engine: AsyncEngine, table: Any) -> int:
    """Return the committed row count of ``table``."""
    async with AsyncSession(engine) as session:
        return int((await session.execute(select(func.count()).select_from(table))).scalar_one())


# What a badge pass may change for a user: the ledger, the announcements, and the
# streak state beside them. The cycle-state row is left out: its schedule and
# watermark are expected to move.
_SEMANTIC_TABLES = (arena_user_badges, arena_notifications, arena_user_ratings)


async def semantic_state(session: AsyncSession) -> dict[str, list[tuple[Any, ...]]]:
    """Return every row, every column, of the tables a badge pass can change, as ``session`` sees them."""
    state: dict[str, list[tuple[Any, ...]]] = {}
    for table in _SEMANTIC_TABLES:
        rows = await session.execute(select(table).order_by(*table.primary_key.columns))
        state[table.name] = [tuple(row) for row in rows]
    return state


async def assert_single_pass_changes_nothing(engine: AsyncEngine, now: datetime) -> dict[str, list[tuple[Any, ...]]]:
    """Run a single-transaction full pass and assert it changed no row, then roll it back.

    The state is read before and after the pass inside the pass's own transaction,
    so an insert, a re-anchor, a revoke or a notification is seen before the
    rollback hides it. Return the state, for further assertions.
    """
    async with AsyncSession(engine) as session:
        before = await semantic_state(session)
        assert await compute_badge_awards(session, full_reconcile=True, now=now) == 0, "nothing inserted"
        after = await semantic_state(session)
        await session.rollback()
    assert after == before, "the single-transaction pass changed the paged pass's ledger"
    return before
