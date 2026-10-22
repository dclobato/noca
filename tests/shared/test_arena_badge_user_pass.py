#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The full pass's per-user families, fed from one streamed read, against their oracles (#322).

A full pass now reads each page's history once (``arena_badge_history``) and
feeds every per-user family from it (``arena_badge_user_pass``). Over random
worlds the ledger it leaves for those families, and the streak columns, must be
what the per-family loaders and rules frozen in ``tests/shared/badge_oracles``
derive, on SQLite and on PostgreSQL. THIS_IS_THE_WAY is compared only for users
without tied DONE judgments of different verdicts, whose old order was undefined
(D1). The stream must not depend on its fetch size, and a hot pair must keep the
per-AC state at one pair.
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import (
    arena_submission_judgments,
    arena_submissions,
    arena_user_badges,
    arena_user_ratings,
)
from shared.enumerations import ArenaBadge, JudgmentStatus, Verdict
from shared.services.arena_badge_history import stream_history
from shared.services.arena_badge_population import POPULATION_BADGES
from shared.services.arena_badge_population_sources import drop_pass_sources, stage_pass_sources
from shared.services.arena_badge_user_pass import _UserPass, page_badges
from shared.services.arena_badge_writer import BadgeAwards
from shared.services.arena_badges import compute_badge_awards
from tests.shared.badge_oracles import anchors, effort_low, effort_medium, lists, sequences, streaks
from tests.shared.badge_oracles import per_ac as per_ac_oracle
from tests.shared.badge_population_world import T0, World, _insert_language, _insert_user, build_world
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401

pytestmark = pytest.mark.asyncio

_NOW = T0 + timedelta(hours=3)
_ORACLE_RULES = (
    effort_low.local_time_awards,
    effort_low.syntax_slayer_awards,
    effort_low.never_surrender_awards,
    effort_low.polyglot_awards,
    effort_low.marathon_awards,
    effort_low.problem_count_awards,
    effort_medium.hat_trick_awards,
    effort_medium.comeback_awards,
)


@pytest.fixture(params=["sqlite", "postgresql"])
def db(request: pytest.FixtureRequest) -> AsyncSession:
    """Yield the SQLite session or the rolled-back PostgreSQL one."""
    name = "session" if request.param == "sqlite" else "postgres_badge_session"
    session: AsyncSession = request.getfixturevalue(name)
    return session


async def _oracle(session: AsyncSession) -> BadgeAwards:
    """Return what the frozen per-user families award on a full pass; writes their streaks."""
    events = await anchors.fetch_full_pass_events(session)
    non_ac = await anchors.fetch_recent_non_ac_submissions(session, True, None, 0)
    desired = per_ac_oracle.per_ac_awards(events, await anchors.load_pair_history(session, events))
    desired |= await streaks.award_streaks(session, events)
    attempts = await anchors.load_user_attempts(session, {e.user_id for e in events}) if events else {}
    for user_id, history in attempts.items():
        for rule in _ORACLE_RULES:
            desired |= {(user_id, badge): anchor for badge, anchor in rule(history).items()}  # type: ignore[arg-type]
    listed = await lists.award_list_badges(session, attempts) if attempts else {}
    desired |= {
        key: value for key, value in listed.items() if key[1] in (ArenaBadge.PHOTO_FINISH, ArenaBadge.EARLY_BIRD)
    }
    desired |= await sequences.award_languages(session, events)
    desired |= await sequences.award_this_is_the_way(session, events)
    desired |= sequences.lococoder_awards(non_ac)
    return desired


async def _ratings(session: AsyncSession) -> set[tuple[object, ...]]:
    columns = (
        arena_user_ratings.c.user_id,
        arena_user_ratings.c.current_streak,
        arena_user_ratings.c.last_ac_date,
        arena_user_ratings.c.longest_streak,
    )
    return {tuple(row) for row in (await session.execute(select(*columns))).all()}


async def _ambiguous_users(session: AsyncSession) -> set[str]:
    """Return users with a submission whose tied DONE judgments disagree on the verdict."""
    j = arena_submission_judgments
    disagreeing = (
        select(j.c.submission_id)
        .where(j.c.status == JudgmentStatus.DONE.value, j.c.final_verdict.isnot(None))
        .group_by(j.c.submission_id, j.c.created_at)
        .having(func.count(func.distinct(j.c.final_verdict)) > 1)
    )
    rows = await session.execute(
        select(arena_submissions.c.user_id).where(arena_submissions.c.id.in_(disagreeing)).distinct()
    )
    return set(rows.scalars())


def _comparable(awards: BadgeAwards, ambiguous: set[str]) -> BadgeAwards:
    return {
        (user_id, badge): anchor
        for (user_id, badge), anchor in awards.items()
        if badge not in POPULATION_BADGES and not (badge is ArenaBadge.THIS_IS_THE_WAY and user_id in ambiguous)
    }


async def _assert_matches_the_oracle(session: AsyncSession) -> None:
    ambiguous = await _ambiguous_users(session)
    async with session.begin_nested() as savepoint:
        await compute_badge_awards(session, full_reconcile=True, now=_NOW)
        ledger = {
            (row.user_id, ArenaBadge(row.badge)): row.submission_id
            for row in (await session.execute(select(arena_user_badges))).all()
        }
        ratings = await _ratings(session)
        await savepoint.rollback()
    async with session.begin_nested() as savepoint:
        oracle = await _oracle(session)
        oracle_ratings = await _ratings(session)
        await savepoint.rollback()
    assert _comparable(ledger, ambiguous) == _comparable(oracle, ambiguous)
    assert ratings == oracle_ratings


async def _submission(
    session: AsyncSession,
    world: World,
    user_id: str,
    problem_id: str,
    at: datetime,
    judgments: list[tuple[JudgmentStatus, Verdict | None, bool]],
    *,
    language_id: str | None = None,
) -> None:
    """Insert one submission with ``(status, verdict, finished)`` judgments, all at ``at``."""
    submission_id = str(uuid.uuid4())
    await session.execute(
        arena_submissions.insert().values(
            id=submission_id,
            user_id=user_id,
            problem_id=problem_id,
            language_id=language_id or world.language_id,
            source_code="print()",
            source_hash=submission_id,
            source_size_bytes=7,
            created_at=at,
        )
    )
    for status, verdict, finished in judgments:
        await session.execute(
            arena_submission_judgments.insert().values(
                id=str(uuid.uuid4()),
                submission_id=submission_id,
                status=status.value,
                autojudge_verdict=verdict.value if verdict else None,
                final_verdict=verdict.value if verdict else None,
                finished_at=at if finished else None,
                created_at=at,
            )
        )


async def _runner(session: AsyncSession, world: World, rng: random.Random) -> str:
    """Add a user with a run of Accepted submissions over 16 distinct problems.

    The noise is pending submissions, which carry no DONE verdict and so neither
    extend nor break the run.
    """
    user_id = await _insert_user(session)
    at = T0
    for problem_id in world.problems[:16]:
        at += timedelta(minutes=rng.choice((1, 30, 300)))
        if rng.random() < 0.2:
            await _submission(session, world, user_id, problem_id, at, [(JudgmentStatus.JUDGING, None, False)])
        await _submission(session, world, user_id, problem_id, at, [(JudgmentStatus.DONE, Verdict.AC, True)])
    return user_id


_BUSY_VERDICTS = (Verdict.AC,) * 4 + (Verdict.WA,) * 4 + (Verdict.RE, Verdict.PE, Verdict.CE, Verdict.TLE)
_BUSY_STEPS = (0, 20, 40, 600, 18_000, 172_800)


async def _busy_user(session: AsyncSession, world: World, rng: random.Random) -> str:
    """Add a user whose dense, many-language history reaches the rarer per-user badges.

    Bursts of failures within 90 seconds, five languages per problem, runs of
    WAs, RE/PE/CE before an AC, weekends, a 31-day gap, and the judgment shapes
    of the world builder: tied verdicts, pending rows, missing ``finished_at``.
    """
    user_id = await _insert_user(session)
    languages = [await _insert_language(session) for _ in range(5)]
    at = T0
    for _ in range(90):
        at += timedelta(seconds=rng.choice(_BUSY_STEPS) if rng.random() > 0.02 else 31 * 86_400)
        first = rng.choice(_BUSY_VERDICTS)
        judgments = [(JudgmentStatus.DONE, first, rng.random() > 0.1)]
        shape = rng.random()
        if shape < 0.12:
            judgments.append((JudgmentStatus.DONE, rng.choice(_BUSY_VERDICTS), True))
        elif shape < 0.17:
            judgments.append((JudgmentStatus.JUDGING, None, False))
        await _submission(
            session,
            world,
            user_id,
            rng.choice(world.problems[:3]),
            at,
            judgments,
            language_id=rng.choice(languages),
        )
    return user_id


@pytest.mark.parametrize("seed", range(10))
async def test_the_streamed_families_match_the_oracle(db: AsyncSession, seed: int) -> None:
    rng = random.Random(6000 + seed)
    world = await build_world(db, rng, now=_NOW, crowd=(0, 21)[seed % 2])
    for _ in range(2):
        await _busy_user(db, world, rng)
    await _assert_matches_the_oracle(db)


@pytest.mark.parametrize("seed", range(3))
async def test_a_long_run_matches_the_oracle(db: AsyncSession, seed: int) -> None:
    rng = random.Random(7000 + seed)
    world = await build_world(db, rng, now=_NOW, problems=18)
    await _runner(db, world, rng)
    await _assert_matches_the_oracle(db)


async def _all_page_users(session: AsyncSession) -> list[str]:
    return sorted(set((await session.execute(select(arena_submissions.c.user_id))).scalars()))


@pytest.mark.parametrize("seed", range(3))
async def test_the_fetch_size_does_not_change_the_page(db: AsyncSession, seed: int) -> None:
    await build_world(db, random.Random(8000 + seed), now=_NOW, crowd=21)
    users = await _all_page_users(db)
    pages = [await page_badges(db, users, yield_per=size) for size in (1, 2, 3, None)]
    assert all(page == pages[0] for page in pages)


async def test_a_hot_pair_keeps_one_pair_of_state(db: AsyncSession) -> None:
    rng = random.Random(9)
    world = await build_world(db, rng, now=_NOW, problems=1)
    hot = await _insert_user(db)
    for index in range(600):  # one pair, many submissions
        verdict = rng.choice((Verdict.AC, Verdict.WA, Verdict.RE))
        at = T0 + timedelta(days=2, seconds=index)
        await _submission(db, world, hot, world.problems[0], at, [(JudgmentStatus.DONE, verdict, True)])
    state: _UserPass | None = None
    async for record in stream_history(db, [hot], yield_per=7):
        state = state or _UserPass(record)
        state.feed(record)
    assert state is not None
    assert len(state._per_ac._prior) == 1
    await _assert_matches_the_oracle(db)


@pytest.mark.parametrize("seed", range(4))
async def test_staged_and_live_memberships_give_the_same_records(db: AsyncSession, seed: int) -> None:
    # The full pass joins the staged badge_pass_members; a standalone read joins
    # the live membership aggregate. Both must see the same set windows.
    rng = random.Random(9000 + seed)
    world = await build_world(db, rng, now=_NOW, crowd=21)
    await _busy_user(db, world, rng)
    users = await _all_page_users(db)
    live = [record async for record in stream_history(db, users, yield_per=3)]
    await stage_pass_sources(db)
    try:
        staged = [record async for record in stream_history(db, users, yield_per=3, staged_members=True)]
        assert staged == live
        assert any(record.set_window for record in live), "the world has eligible set submissions"
        assert await page_badges(db, users, staged_members=True) == await page_badges(db, users)
    finally:
        await drop_pass_sources(db)
