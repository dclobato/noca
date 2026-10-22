#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The full pass's population badges in SQL against their frozen oracles (#322).

``arena_badge_population`` derives FIRST_SOLVER, FIRST_TO_HAND_IN, ALMOST_LATE,
CLEAN_CODE, ROCK_CRACKER, LONE_WOLF, FLAWLESS, FULL_CLEAR, EXPLORER and
FULL_HOUSE in the database. Over random worlds -- tied, superseded, pending and
unfinished judgments, missing metrics, solves without a live AC, membership
histories, sets around their deadline, and categories -- it must award exactly
what the Python rules frozen in ``tests/shared/badge_oracles`` award, on SQLite
and on PostgreSQL.
"""

from __future__ import annotations

import math
import random
from datetime import timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_problem_sets, arena_submission_judgments, arena_submissions, arena_users
from shared.enumerations import ArenaBadge
from shared.services.arena_badge_data import load_first_ac_submissions
from shared.services.arena_badge_population import (
    POPULATION_BADGES,
    build_pass_population,
    drop_pass_population,
    read_pass_population,
)
from tests.shared import badge_oracles
from tests.shared.badge_oracles import anchors as anchors_oracle
from tests.shared.badge_oracles.population import POPULATION_BADGES as ORACLE_BADGES
from tests.shared.badge_oracles.population import population_awards
from tests.shared.badge_population_world import T0, _insert_user, build_world
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401

pytestmark = pytest.mark.asyncio

_NOW = T0 + timedelta(hours=3)


@pytest.fixture(params=["sqlite", "postgresql"])
def db(request: pytest.FixtureRequest) -> AsyncSession:
    """Yield the SQLite session or the rolled-back PostgreSQL one."""
    name = "session" if request.param == "sqlite" else "postgres_badge_session"
    session: AsyncSession = request.getfixturevalue(name)
    return session


async def _sql_population(session: AsyncSession) -> dict[tuple[str, ArenaBadge], str]:
    await build_pass_population(session, now=_NOW)
    try:
        return await read_pass_population(session)
    finally:
        await drop_pass_population(session)


async def test_world_users_do_not_depend_on_random_username_defaults(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """World users stay unique even when the random default always collides."""
    username_default = arena_users.c.username.default
    assert username_default is not None
    monkeypatch.setattr(username_default, "arg", lambda context: "colliding-default")
    user_ids = [await _insert_user(db), await _insert_user(db)]
    usernames = (await db.execute(select(arena_users.c.username).where(arena_users.c.id.in_(user_ids)))).scalars().all()
    assert len(set(usernames)) == 2


async def test_the_sql_band_is_the_floored_five_percent() -> None:
    # The SQL keeps a rank r when r * 20 <= N, i.e. r <= N // 20; the Python rule
    # used floor(0.05 * N), whose float product must never land on the other side.
    assert all(math.floor(0.05 * n) == n // 20 for n in range(1_000_001))


async def test_the_population_badges_are_the_oracles() -> None:
    assert POPULATION_BADGES == ORACLE_BADGES
    assert badge_oracles.__doc__


@pytest.mark.parametrize("seed", range(12))
async def test_population_matches_the_oracle(db: AsyncSession, seed: int) -> None:
    await build_world(db, random.Random(seed), now=_NOW)
    assert await _sql_population(db) == await population_awards(db, now=_NOW)


@pytest.mark.parametrize("seed", range(8))
async def test_a_ranked_crowd_matches_the_oracle(db: AsyncSession, seed: int) -> None:
    # Enough solvers of one problem for CLEAN_CODE to rank, with quantized metrics.
    crowd = (19, 21, 40, 61, 25, 45, 80, 33)[seed]  # around the 20-solver minimum and the band's steps
    await build_world(db, random.Random(1000 + seed), now=_NOW, crowd=crowd)
    assert await _sql_population(db) == await population_awards(db, now=_NOW)


async def test_almost_late_follows_now_around_the_deadline(db: AsyncSession) -> None:
    world = await build_world(db, random.Random(7), now=_NOW)
    await db.execute(update(arena_problem_sets).where(arena_problem_sets.c.id.in_(world.sets)).values(deadline=_NOW))
    for now in (_NOW - timedelta(microseconds=1), _NOW, _NOW + timedelta(seconds=1)):
        await build_pass_population(db, now=now)
        sql = await read_pass_population(db)
        await drop_pass_population(db)
        oracle = await population_awards(db, now=now)
        assert {k: v for k, v in sql.items() if k[1] is ArenaBadge.ALMOST_LATE} == {
            k: v for k, v in oracle.items() if k[1] is ArenaBadge.ALMOST_LATE
        }


async def test_two_passes_in_one_transaction_never_share_rows(db: AsyncSession) -> None:
    await build_world(db, random.Random(3), now=_NOW)
    first = await _sql_population(db)
    # Change the evidence between the passes: every judgment loses its finish time,
    # so no event remains and every event-gated badge must go.
    await db.execute(update(arena_submission_judgments).values(finished_at=None))
    second = await _sql_population(db)
    assert second == await population_awards(db, now=_NOW)
    ungated = (ArenaBadge.CLEAN_CODE, ArenaBadge.ROCK_CRACKER, ArenaBadge.ALMOST_LATE)
    assert not {key for key in second if key[1] not in ungated}
    assert {key for key in first if key[1] not in ungated}, "the first pass awarded event-gated badges"


async def test_the_pass_table_is_gone_after_the_pass(db: AsyncSession) -> None:
    await build_pass_population(db, now=_NOW)
    await drop_pass_population(db)
    with pytest.raises(Exception, match="badge_pass_population"):
        await db.execute(text("SELECT 1 FROM badge_pass_population"))


async def test_read_by_users_returns_only_their_rows(db: AsyncSession) -> None:
    await build_world(db, random.Random(5), now=_NOW, crowd=40)
    everyone = await _sql_population(db)
    some = {user_id for user_id, _ in list(everyone)[::2]}
    await build_pass_population(db, now=_NOW)
    try:
        assert await read_pass_population(db, some) == {k: v for k, v in everyone.items() if k[0] in some}
    finally:
        await drop_pass_population(db)


@pytest.mark.parametrize("seed", range(4))
async def test_first_ac_anchors_match_the_oracle(db: AsyncSession, seed: int) -> None:
    world = await build_world(db, random.Random(2000 + seed), now=_NOW)
    pairs = {(u, p) for u in world.users for p in world.problems}
    assert await load_first_ac_submissions(db, pairs) == await anchors_oracle.load_first_ac_submissions(db, pairs)


async def test_an_unfinished_ac_still_anchors(db: AsyncSession) -> None:
    world = await build_world(db, random.Random(11), now=_NOW)
    mine = select(arena_submissions.c.id).where(arena_submissions.c.user_id.in_(world.users))
    await db.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id.in_(mine))
        .values(finished_at=None)
    )
    pairs = {(u, p) for u in world.users for p in world.problems}
    anchors = await load_first_ac_submissions(db, pairs)
    assert anchors == await anchors_oracle.load_first_ac_submissions(db, pairs)
    assert anchors, "a world with live ACs keeps their anchors without finished_at"
