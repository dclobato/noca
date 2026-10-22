#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The badge writer's explicit scope and its batched re-anchor (#322).

A full pass applied in pieces names, per call, the users whose complete desired
state it carries. Revocation and re-anchoring must stay inside that scope, and a
re-anchor is one ``UPDATE`` per chunk rather than one per badge. Each case runs on
SQLite and on a real PostgreSQL database, where ``badge`` is a native enum.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_notifications, arena_user_badges
from shared.enumerations import ArenaBadge, ArenaNotificationKind
from shared.services import arena_badge_writer
from shared.services.arena_badge_writer import BadgeAwards, apply_badge_awards
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401
from tests.shared.test_arena_badge_tied_judgments import _AC_AT, _accept, _new_pair

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=["sqlite", "postgresql"])
def db(request: pytest.FixtureRequest) -> AsyncSession:
    """Yield the SQLite session or the rolled-back PostgreSQL one."""
    name = "session" if request.param == "sqlite" else "postgres_badge_session"
    session: AsyncSession = request.getfixturevalue(name)
    return session


async def _holder(session: AsyncSession) -> tuple[str, list[str]]:
    """Insert a user with three Accepted submissions; return the user and them."""
    pair = await _new_pair(session)
    submissions = [await _accept(session, pair, _AC_AT + timedelta(hours=hour)) for hour in (1, 2, 3)]
    return pair[0], submissions


async def _ledger(session: AsyncSession, user_ids: set[str]) -> dict[tuple[str, str], tuple[str, str, Any]]:
    """Return ``(user, badge) -> (row id, submission id, awarded_at)`` for ``user_ids``."""
    rows = (
        await session.execute(
            select(
                arena_user_badges.c.user_id,
                arena_user_badges.c.badge,
                arena_user_badges.c.id,
                arena_user_badges.c.submission_id,
                arena_user_badges.c.awarded_at,
            ).where(arena_user_badges.c.user_id.in_(user_ids))
        )
    ).all()
    badge_value = lambda badge: badge.value if isinstance(badge, ArenaBadge) else badge  # noqa: E731
    return {(r.user_id, badge_value(r.badge)): (r.id, r.submission_id, r.awarded_at) for r in rows}


async def _badge_notifications(session: AsyncSession, user_id: str) -> int:
    """Count a user's BADGE_AWARDED notifications."""
    return len(
        (
            await session.execute(
                select(arena_notifications.c.id).where(
                    arena_notifications.c.user_id == user_id,
                    arena_notifications.c.notification_kind == ArenaNotificationKind.BADGE_AWARDED.value,
                )
            )
        ).all()
    )


@contextmanager
def _statements(session: AsyncSession) -> Iterator[list[str]]:
    """Collect every SQL statement executed on ``session`` inside the block."""
    seen: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _many: bool) -> None:
        seen.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def _writes(statements: list[str]) -> list[str]:
    """Return the statements that write to the badge ledger."""
    return [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "WITH"))]


async def test_a_scoped_revocation_never_touches_users_outside_the_scope(db: AsyncSession) -> None:
    inside, inside_subs = await _holder(db)
    outside, outside_subs = await _holder(db)
    await apply_badge_awards(
        db,
        {(inside, ArenaBadge.HELLO_WORLD): inside_subs[0], (outside, ArenaBadge.HELLO_WORLD): outside_subs[0]},
        full_reconcile=True,
        scope_user_ids={inside, outside},
    )

    counts = await apply_badge_awards(db, {}, full_reconcile=True, scope_user_ids={inside})

    assert counts.revoked == 1
    assert set(await _ledger(db, {inside, outside})) == {(outside, ArenaBadge.HELLO_WORLD.value)}


async def test_desired_naming_a_user_outside_the_scope_is_refused(db: AsyncSession) -> None:
    inside, _ = await _holder(db)
    outside, outside_subs = await _holder(db)

    with pytest.raises(ValueError, match="outside the scope"):
        await apply_badge_awards(
            db, {(outside, ArenaBadge.HELLO_WORLD): outside_subs[0]}, full_reconcile=True, scope_user_ids={inside}
        )


async def test_a_reanchor_keeps_the_row_identity_and_awarded_at(db: AsyncSession) -> None:
    user, subs = await _holder(db)
    await apply_badge_awards(db, {(user, ArenaBadge.HELLO_WORLD): subs[0]}, full_reconcile=True, scope_user_ids={user})
    before = (await _ledger(db, {user}))[(user, ArenaBadge.HELLO_WORLD.value)]

    counts = await apply_badge_awards(
        db, {(user, ArenaBadge.HELLO_WORLD): subs[1]}, full_reconcile=True, scope_user_ids={user}
    )

    after = (await _ledger(db, {user}))[(user, ArenaBadge.HELLO_WORLD.value)]
    assert (counts.inserted, counts.reanchored, counts.revoked) == (0, 1, 0)
    assert after == (before[0], subs[1], before[2])
    assert await _badge_notifications(db, user) == 1


async def test_an_unchanged_ledger_receives_no_write(db: AsyncSession) -> None:
    user, subs = await _holder(db)
    desired: BadgeAwards = {(user, ArenaBadge.HELLO_WORLD): subs[0], (user, ArenaBadge.ONE_SHOT): subs[1]}
    await apply_badge_awards(db, desired, full_reconcile=True, scope_user_ids={user})

    with _statements(db) as seen:
        counts = await apply_badge_awards(db, desired, full_reconcile=True, scope_user_ids={user})

    assert (counts.inserted, counts.reanchored, counts.revoked) == (0, 0, 0)
    assert _writes(seen) == []


async def test_a_reanchor_is_one_statement_per_chunk(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    badges = (ArenaBadge.HELLO_WORLD, ArenaBadge.ONE_SHOT, ArenaBadge.NIGHT_WORKER, ArenaBadge.WEEKEND_WORKER)
    users = [await _holder(db) for _ in range(2)]
    first: BadgeAwards = {(u, b): subs[0] for u, subs in users for b in badges}
    moved: BadgeAwards = {(u, b): subs[2] for u, subs in users for b in badges}
    scope = {u for u, _ in users}
    await apply_badge_awards(db, first, full_reconcile=True, scope_user_ids=scope)
    monkeypatch.setattr(arena_badge_writer, "_CHUNK", 3)

    with _statements(db) as seen:
        counts = await apply_badge_awards(db, moved, full_reconcile=True, scope_user_ids=scope)

    assert counts.reanchored == 8
    assert len([s for s in _writes(seen) if "UPDATE" in s.upper()]) == 3  # ceil(8 / 3)
    ledger = await _ledger(db, scope)
    assert {anchor for _, anchor, _ in ledger.values()} == {subs[2] for _, subs in users}


async def test_the_reanchor_guard_skips_a_row_that_already_holds_its_anchor(db: AsyncSession) -> None:
    user, subs = await _holder(db)
    key = (user, ArenaBadge.HELLO_WORLD)
    await apply_badge_awards(db, {key: subs[1]}, full_reconcile=True, scope_user_ids={user})
    before = (await _ledger(db, {user}))[(user, key[1].value)]

    # A stale in-memory view claims the row still names subs[0]: the statement goes
    # out, and its guard is what keeps the row that already holds subs[1] untouched.
    with _statements(db) as seen:
        await arena_badge_writer._reanchor(db, {key: subs[1]}, {key: subs[0]})

    (update_sql,) = _writes(seen)
    guard = "IS DISTINCT FROM" if db.get_bind().dialect.name == "postgresql" else "IS NOT"
    assert f"submission_id {guard} moved.submission_id" in update_sql
    assert (await _ledger(db, {user}))[(user, key[1].value)] == before


async def test_a_scoped_reearn_notifies_again(db: AsyncSession) -> None:
    user, subs = await _holder(db)
    desired = {(user, ArenaBadge.HELLO_WORLD): subs[0]}
    await apply_badge_awards(db, desired, full_reconcile=True, scope_user_ids={user})
    await apply_badge_awards(db, {}, full_reconcile=True, scope_user_ids={user})

    counts = await apply_badge_awards(db, desired, full_reconcile=True, scope_user_ids={user})

    assert counts.inserted == 1
    assert await _badge_notifications(db, user) == 2
