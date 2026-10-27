#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The full pass in batches of users (#322).

``arena_badge_reconcile`` applies a full pass one page of users at a time. The
split must not show: pages of 1, 2 and the default size give the same ledger,
streaks, notifications and watermark, before and after the evidence changes,
on SQLite and on PostgreSQL. A user is in one page only, so they get at most one
notification per pass; a holder with no history is still visited and revoked; a
second pass writes nothing to the ledger; the caller's rollback undoes it all;
and no statement binds more parameters as the platform grows.
"""

from __future__ import annotations

import random
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.badge_bench.metrics import fingerprint
from shared.db_schema.arena import (
    arena_badge_cycle_state,
    arena_notifications,
    arena_submission_judgments,
    arena_user_badges,
    arena_user_ratings,
)
from shared.enumerations import ArenaBadge, ArenaNotificationKind, Verdict
from shared.services import (
    arena_badge_attempts,
    arena_badge_data,
    arena_badge_population,
    arena_badge_reconcile,
    arena_badge_rules,
    arena_badge_rules_lists,
    arena_badge_writer,
    arena_notification_service,
)
from shared.services.arena_badges import compute_badge_awards
from tests.shared.badge_population_world import T0, _insert_user, build_world
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401

pytestmark = pytest.mark.asyncio

_NOW = T0 + timedelta(hours=3)

Snapshot = tuple[frozenset[tuple[str, str, str]], frozenset[tuple[Any, ...]], frozenset[tuple[str, int]], Any]


@pytest.fixture(params=["sqlite", "postgresql"])
def db(request: pytest.FixtureRequest) -> AsyncSession:
    """Yield the SQLite session or the rolled-back PostgreSQL one."""
    name = "session" if request.param == "sqlite" else "postgres_badge_session"
    session: AsyncSession = request.getfixturevalue(name)
    return session


async def _snapshot(session: AsyncSession) -> Snapshot:
    """Return the ledger, the streak columns, notifications per user, and the watermark."""
    ledger = frozenset(
        (row.user_id, ArenaBadge(row.badge).value, row.submission_id)
        for row in (await session.execute(select(arena_user_badges))).all()
    )
    ratings = frozenset(
        tuple(row)
        for row in (
            await session.execute(
                select(
                    arena_user_ratings.c.user_id,
                    arena_user_ratings.c.current_streak,
                    arena_user_ratings.c.last_ac_date,
                    arena_user_ratings.c.longest_streak,
                )
            )
        ).all()
    )
    notified = Counter(
        (
            await session.execute(
                select(arena_notifications.c.user_id).where(
                    arena_notifications.c.notification_kind == ArenaNotificationKind.BADGE_AWARDED.value
                )
            )
        ).scalars()
    )
    watermark = (await session.execute(select(arena_badge_cycle_state.c.last_processed_at))).scalar()
    return ledger, ratings, frozenset(notified.items()), watermark


async def _pass_with_batch(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, size: int) -> Snapshot:
    """Run a full pass with pages of ``size`` users in a savepoint; return what it left, then undo it."""
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", size)
    async with session.begin_nested() as savepoint:
        await compute_badge_awards(session, full_reconcile=True, now=_NOW)
        snapshot = await _snapshot(session)
        await savepoint.rollback()
    return snapshot


async def _same_for_every_batch_size(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Snapshot:
    snapshots = [await _pass_with_batch(session, monkeypatch, size) for size in (1, 2, 1000)]
    assert snapshots[0] == snapshots[1] == snapshots[2]
    return snapshots[0]


@pytest.mark.parametrize(("seed", "crowd"), [(0, 0), (1, 0), (2, 25), (3, 45)])
async def test_the_batch_size_does_not_change_the_pass(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, seed: int, crowd: int
) -> None:
    await build_world(db, random.Random(3000 + seed), now=_NOW, crowd=crowd)
    _, _, notified_before, _ = await _snapshot(db)
    ledger, _, notified, _ = await _same_for_every_batch_size(db, monkeypatch)
    assert ledger, "the world earns badges"
    increments = Counter(dict(notified)) - Counter(dict(notified_before))
    assert increments and set(increments.values()) == {1}, "one notification per user per pass"


@pytest.mark.parametrize("seed", range(3))
async def test_the_batch_size_does_not_change_reconciliation(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    # Re-anchoring, revocation and re-earning across pages: a first pass writes the
    # ledger, then a third of its anchors lose their AC and new ACs appear.
    rng = random.Random(4000 + seed)
    await build_world(db, rng, now=_NOW, crowd=21)
    await compute_badge_awards(db, full_reconcile=True, now=_NOW)
    anchors = sorted({row.submission_id for row in (await db.execute(select(arena_user_badges))).all()})
    lost = rng.sample(anchors, len(anchors) // 3)
    await db.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id.in_(lost))
        .values(final_verdict=Verdict.WA.value)
    )
    await build_world(db, rng, now=_NOW)
    await _same_for_every_batch_size(db, monkeypatch)


async def test_a_holder_without_history_is_revoked(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await build_world(db, random.Random(5), now=_NOW)
    submission_id = (await db.execute(select(arena_submission_judgments.c.submission_id).limit(1))).scalar_one()
    # A badge row is the stranger's only trace: they have no submission at all.
    stranger = await _insert_user(db)
    await db.execute(
        arena_user_badges.insert().values(
            id=str(uuid.uuid4()), user_id=stranger, badge=ArenaBadge.HELLO_WORLD, submission_id=submission_id
        )
    )
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)
    await compute_badge_awards(db, full_reconcile=True, now=_NOW)
    held = (await db.execute(select(arena_user_badges.c.badge).where(arena_user_badges.c.user_id == stranger))).all()
    assert held == []


async def test_a_second_pass_writes_nothing_to_the_ledger(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await build_world(db, random.Random(6), now=_NOW, crowd=21)
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 2)
    await compute_badge_awards(db, full_reconcile=True, now=_NOW)
    with _statements(db) as seen:
        inserted = await compute_badge_awards(db, full_reconcile=True, now=_NOW)
    assert inserted == 0
    ledger_writes = [
        s
        for s, _ in seen
        if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "WITH"))
        and ("arena_user_badges" in s or "arena_notifications" in s)
    ]
    assert ledger_writes == []


async def test_the_callers_rollback_undoes_the_pass(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await build_world(db, random.Random(8), now=_NOW, crowd=21)
    before = await _snapshot(db)
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 2)
    async with db.begin_nested() as savepoint:
        await compute_badge_awards(db, full_reconcile=True, now=_NOW)
        assert await _snapshot(db) != before
        await savepoint.rollback()
    assert await _snapshot(db) == before


async def test_an_empty_platform_runs_clean(session: AsyncSession) -> None:
    assert await compute_badge_awards(session, full_reconcile=True, now=_NOW) == 0
    assert (await session.execute(select(func.count()).select_from(arena_user_badges))).scalar() == 0


@contextmanager
def _statements(session: AsyncSession) -> Iterator[list[tuple[str, int]]]:
    """Collect every statement executed on ``session`` with its bind parameter count."""
    seen: list[tuple[str, int]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, params: Any, _context: Any, many: bool) -> None:
        rows = params if many else [params]
        seen.append((statement, max((len(row) for row in rows), default=0)))

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", capture)


async def _max_params(session: AsyncSession, worlds: int, seed: int, problems: int | None = None) -> dict[str, int]:
    """Return the most parameters each statement shape bound during a full pass."""
    rng = random.Random(seed)
    for _ in range(worlds):
        await build_world(session, rng, now=_NOW, crowd=21, problems=problems)
    async with session.begin_nested() as savepoint:
        with _statements(session) as seen:
            await compute_badge_awards(session, full_reconcile=True, now=_NOW)
        await savepoint.rollback()
    shapes: dict[str, int] = {}
    for statement, params in seen:
        shape = fingerprint(statement)  # IN lists and VALUES rows of any length share one
        shapes[shape] = max(shapes.get(shape, 0), params)
    return shapes


async def test_no_statement_grows_with_the_platform(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # Tiny bounds and a platform several times larger than them -- more users,
    # and users whose history spans more problems: every list a statement binds
    # must be capped by a constant, never by the population.
    for module, name in (
        (arena_badge_reconcile, "USER_BATCH"),
        (arena_badge_reconcile, "ANCHOR_LOCK_CHUNK"),
        (arena_badge_data, "LIST_CHUNK"),
        (arena_badge_writer, "_CHUNK"),
        (arena_badge_attempts, "_USER_CHUNK"),
        (arena_badge_rules_lists, "_CHUNK"),
        (arena_badge_rules, "_STREAK_USER_CHUNK"),
        (arena_badge_population, "_USER_CHUNK"),
        (arena_notification_service, "_INSERT_CHUNK"),
    ):
        monkeypatch.setattr(module, name, 2)
    small = await _max_params(session, worlds=1, seed=9)
    large = await _max_params(session, worlds=4, seed=10, problems=24)
    ceiling = max(small.values())
    grown = {shape: params for shape, params in large.items() if params > small.get(shape, ceiling)}
    assert grown == {}
    assert ceiling < 100
