#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The full pass's shared page body and its anchor check (#323).

``reconcile_page`` publishes a page's users completely or not at all: before its
first write it checks, and on PostgreSQL locks, every anchor the page's desired
badges name. A staged population row whose submission was deleted after staging
raises :class:`StaleBadgePage`, with nothing written for anyone on the page.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import (
    arena_notifications,
    arena_submission_judgments,
    arena_submissions,
    arena_user_badges,
    arena_user_ratings,
)
from shared.enumerations import Verdict
from shared.services import arena_badge_reconcile
from shared.services.arena_badge_population import build_pass_population, drop_pass_population, read_pass_population
from shared.services.arena_badge_reconcile import StaleBadgePage, protect_anchors, reconcile_page
from tests.shared.test_arena_new_badges_service import _new_problem, _new_user, _submit

pytestmark = pytest.mark.asyncio

_JUDGED = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _JUDGED + timedelta(hours=2)


async def _count(session: AsyncSession, table: object) -> int:
    return int((await session.execute(select(func.count()).select_from(table))).scalar_one())  # type: ignore[arg-type]


async def _world(session: AsyncSession) -> tuple[list[str], str]:
    """Two users with an accepted submission each; return them and the first one's submission."""
    first = await _new_user(session)
    second = await _new_user(session)
    problem = await _new_problem(session, first)
    solved = await _submit(session, first, problem, Verdict.AC, _JUDGED)
    await _submit(session, second, problem, Verdict.AC, _JUDGED + timedelta(minutes=5))
    return sorted([first, second]), solved


async def test_a_page_publishes_every_desired_badge_of_its_users(session: AsyncSession) -> None:
    users, _ = await _world(session)
    await build_pass_population(session, now=_NOW)
    try:
        result = await reconcile_page(session, users)
    finally:
        await drop_pass_population(session)
    assert result.counts.inserted == await _count(session, arena_user_badges) > 0
    assert result.counts.notified == 2
    assert result.last_finished_at is not None


async def test_a_deleted_population_anchor_stops_the_page_before_any_write(session: AsyncSession) -> None:
    users, _ = await _world(session)
    await build_pass_population(session, now=_NOW)
    try:
        population = await read_pass_population(session, users)
        assert population, "the world has a population badge"
        stale = next(iter(population.values()))
        # Deleted after staging: the staged row now names a submission that is gone.
        await session.execute(
            delete(arena_submission_judgments).where(arena_submission_judgments.c.submission_id == stale)
        )
        await session.execute(delete(arena_submissions).where(arena_submissions.c.id == stale))
        with pytest.raises(StaleBadgePage):
            await reconcile_page(session, users)
    finally:
        await drop_pass_population(session)
    assert await _count(session, arena_user_badges) == 0, "no user of the page was published"
    assert await _count(session, arena_notifications) == 0
    assert await _count(session, arena_user_ratings) == 0, "not even the streak upsert ran"


async def test_protecting_anchors_checks_every_chunk(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arena_badge_reconcile, "ANCHOR_LOCK_CHUNK", 1)
    user = await _new_user(session)
    problem = await _new_problem(session, user)
    anchors = [await _submit(session, user, problem, Verdict.AC, _JUDGED + timedelta(minutes=i)) for i in range(3)]
    await protect_anchors(session, [*anchors, anchors[0]])  # duplicates are one anchor
    await protect_anchors(session, [])
    with pytest.raises(StaleBadgePage, match="1 anchor"):
        await protect_anchors(session, [*anchors, "no-such-submission"])
