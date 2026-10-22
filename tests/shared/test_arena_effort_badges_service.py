#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Ledger-level tests for the effort badges: grant, revoke, re-anchor, idempotence."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import (
    arena_problem_categories,
    arena_problem_category_map,
    arena_problem_set_problems,
    arena_problem_sets,
    arena_problem_solvers,
    arena_problems,
    arena_submission_judgments,
    arena_submissions,
    arena_user_badges,
)
from shared.enumerations import ArenaBadge, ArenaClassMembershipStatus, JudgmentStatus, Verdict
from shared.services.arena_badges import compute_badge_awards
from tests.shared.test_arena_new_badges_service import (
    _badges,
    _new_problem,
    _new_problem_set,
    _new_user,
    _set_membership,
    _submit,
)

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


async def _anchor(session: AsyncSession, user_id: str, badge: ArenaBadge) -> str | None:
    """Return the submission anchoring ``badge`` for ``user_id``."""
    return (
        await session.execute(
            select(arena_user_badges.c.submission_id).where(
                arena_user_badges.c.user_id == user_id, arena_user_badges.c.badge == badge.value
            )
        )
    ).scalar_one_or_none()


async def _full(session: AsyncSession) -> int:
    return await compute_badge_awards(session, full_reconcile=True)


async def test_polyglot_is_revoked_when_an_ac_is_rejudged_and_regranted(session: AsyncSession) -> None:
    """Dropping to 4 language ids revokes POLYGLOT on the full pass; restoring grants it again."""
    user = await _new_user(session)
    problem = str(uuid.uuid4())
    ids = [
        await _submit(session, user, problem, Verdict.AC, T0 + timedelta(minutes=i), language_id=f"l{i}")
        for i in range(5)
    ]
    await _full(session)
    assert ArenaBadge.POLYGLOT in await _badges(session, user)
    assert await _anchor(session, user, ArenaBadge.POLYGLOT) == ids[4]

    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id == ids[4])
        .values(final_verdict=Verdict.WA.value)
    )
    await _full(session)
    assert ArenaBadge.POLYGLOT not in await _badges(session, user)

    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id == ids[4])
        .values(final_verdict=Verdict.AC.value)
    )
    await _full(session)
    assert ArenaBadge.POLYGLOT in await _badges(session, user)


async def test_alternative_evidence_reanchors_and_keeps_awarded_at(session: AsyncSession) -> None:
    """Losing the anchor AC re-anchors to a later qualifying AC without a new awarded_at."""
    user = await _new_user(session)
    day = datetime(2026, 3, 10, 5, 30, tzinfo=UTC)
    first = await _submit(session, user, str(uuid.uuid4()), Verdict.AC, day)
    second = await _submit(session, user, str(uuid.uuid4()), Verdict.AC, day + timedelta(days=1))
    await _full(session)
    assert await _anchor(session, user, ArenaBadge.EARLY_RISER) == first
    stamp = (
        await session.execute(select(arena_user_badges.c.awarded_at).where(arena_user_badges.c.badge == "earlyriser"))
    ).scalar_one()

    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id == first)
        .values(final_verdict=Verdict.WA.value)
    )
    await _full(session)
    assert await _anchor(session, user, ArenaBadge.EARLY_RISER) == second
    kept = (
        await session.execute(select(arena_user_badges.c.awarded_at).where(arena_user_badges.c.badge == "earlyriser"))
    ).scalar_one()
    assert kept == stamp


async def test_deleting_sole_anchor_removes_badge_and_rerun_is_idempotent(session: AsyncSession) -> None:
    """Deleting the only evidence removes the badge; an unchanged second pass inserts nothing."""
    user = await _new_user(session)
    sub = await _submit(session, user, str(uuid.uuid4()), Verdict.AC, datetime(2026, 12, 25, 9, tzinfo=UTC))
    assert await _full(session) >= 1
    assert ArenaBadge.SANTAS_HELPER in await _badges(session, user)
    assert await _full(session) == 0

    await session.execute(delete(arena_submission_judgments).where(arena_submission_judgments.c.submission_id == sub))
    await session.execute(delete(arena_submissions).where(arena_submissions.c.id == sub))
    await _full(session)
    assert ArenaBadge.SANTAS_HELPER not in await _badges(session, user)


async def test_incremental_pass_never_revokes(session: AsyncSession) -> None:
    """A partial pass may grant but leaves a no-longer-qualifying badge for the full pass."""
    user = await _new_user(session)
    sub = await _submit(session, user, str(uuid.uuid4()), Verdict.AC, datetime(2026, 3, 10, 5, 30, tzinfo=UTC))
    await _full(session)
    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id == sub)
        .values(final_verdict=Verdict.WA.value)
    )
    await compute_badge_awards(session, full_reconcile=False)
    assert ArenaBadge.EARLY_RISER in await _badges(session, user)
    await _full(session)
    assert ArenaBadge.EARLY_RISER not in await _badges(session, user)


async def test_problem_counts_anchor_by_submission_time_not_judgment_time(session: AsyncSession) -> None:
    """The 50th problem is chosen by (created_at, id), even when judgments finish out of order."""
    user = await _new_user(session)
    ids: list[str] = []
    for i in range(50):
        ids.append(await _submit(session, user, str(uuid.uuid4()), Verdict.AC, T0 + timedelta(minutes=i)))
    # The earliest submission is judged last: solved_at ordering would make it the 50th.
    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id == ids[0])
        .values(finished_at=T0 + timedelta(days=1))
    )
    await _full(session)
    assert await _anchor(session, user, ArenaBadge.PROBLEMS_50) == ids[49]
    assert await _anchor(session, user, ArenaBadge.PROBLEMS_10) == ids[9]


async def test_photo_finish_and_early_bird_use_submission_time_and_membership(session: AsyncSession) -> None:
    """Window edges are strict/inclusive as specified; non-members earn neither."""
    user, outsider = await _new_user(session), await _new_user(session)
    problem = await _new_problem(session, user)
    deadline = T0 + timedelta(days=2)
    set_id = await _new_problem_set(session, [problem], deadline=deadline, members=[user])
    await session.execute(update(arena_problem_sets).where(arena_problem_sets.c.id == set_id).values(starts_on=T0))
    await _submit(session, user, problem, Verdict.AC, T0, problem_set_id=set_id)
    await _submit(
        session, outsider, problem, Verdict.AC, deadline - timedelta(minutes=9, seconds=59), problem_set_id=set_id
    )
    await _full(session)
    assert ArenaBadge.EARLY_BIRD in await _badges(session, user)
    assert ArenaBadge.PHOTO_FINISH not in await _badges(session, user)
    assert not {ArenaBadge.EARLY_BIRD, ArenaBadge.PHOTO_FINISH} & await _badges(session, outsider)

    await _set_membership(session, str(await _class_of(session, set_id)), outsider, ArenaClassMembershipStatus.ACTIVE)
    await _full(session)
    assert ArenaBadge.PHOTO_FINISH in await _badges(session, outsider)


async def _class_of(session: AsyncSession, set_id: str) -> str:
    return (
        await session.execute(select(arena_problem_sets.c.class_id).where(arena_problem_sets.c.id == set_id))
    ).scalar_one()


async def test_photo_finish_exact_boundaries(session: AsyncSession) -> None:
    """Exactly 10 minutes before and exactly at the deadline do not qualify."""
    user = await _new_user(session)
    problem = await _new_problem(session, user)
    deadline = T0 + timedelta(days=1)
    set_id = await _new_problem_set(session, [problem], deadline=deadline, members=[user])
    await _submit(session, user, problem, Verdict.AC, deadline - timedelta(minutes=10), problem_set_id=set_id)
    await _submit(session, user, problem, Verdict.AC, deadline, problem_set_id=set_id)
    await _full(session)
    assert ArenaBadge.PHOTO_FINISH not in await _badges(session, user)


async def test_flawless_blocks_on_any_non_ac_attempt_and_ignores_other_problems(session: AsyncSession) -> None:
    """All attempts on the set's problems must be AC; an error elsewhere does not matter."""
    user = await _new_user(session)
    p1, p2, other = [await _new_problem(session, user) for _ in range(3)]
    set_id = await _new_problem_set(session, [p1, p2], members=[user])
    await _submit(session, user, other, Verdict.WA, T0)
    await _submit(session, user, p1, Verdict.AC, T0 + timedelta(minutes=1))
    last = await _submit(session, user, p2, Verdict.AC, T0 + timedelta(minutes=2))
    await _full(session)
    assert await _anchor(session, user, ArenaBadge.FLAWLESS) == last

    await _submit(session, user, p1, Verdict.WA, T0 + timedelta(minutes=3))
    await _full(session)
    assert ArenaBadge.FLAWLESS not in await _badges(session, user)

    await session.execute(
        delete(arena_problem_set_problems).where(arena_problem_set_problems.c.problem_set_id == set_id)
    )
    await _full(session)
    assert ArenaBadge.FLAWLESS not in await _badges(session, user)


async def test_flawless_pending_attempt_blocks(session: AsyncSession) -> None:
    """An attempt with no judgment blocks FLAWLESS until it becomes AC."""
    user = await _new_user(session)
    problem = await _new_problem(session, user)
    await _new_problem_set(session, [problem], members=[user])
    await _submit(session, user, problem, Verdict.AC, T0)
    pending = str(uuid.uuid4())
    await session.execute(
        arena_submissions.insert().values(
            id=pending,
            user_id=user,
            problem_id=problem,
            language_id="gcc-c17",
            source_code="x",
            source_hash=pending,
            source_size_bytes=1,
            created_at=T0 + timedelta(minutes=1),
        )
    )
    await _full(session)
    assert ArenaBadge.FLAWLESS not in await _badges(session, user)


async def test_lone_wolf_revoked_by_second_active_solver_through_same_set(session: AsyncSession) -> None:
    """A second active solver via the same set revokes; a catalogue-only solver does not."""
    wolf, peer = await _new_user(session), await _new_user(session)
    problem = await _new_problem(session, wolf)
    set_id = await _new_problem_set(session, [problem], members=[wolf, peer])
    anchor = await _submit(session, wolf, problem, Verdict.AC, T0, problem_set_id=set_id)
    await _submit(session, peer, problem, Verdict.AC, T0 + timedelta(minutes=1))  # catalogue
    await _full(session)
    assert await _anchor(session, wolf, ArenaBadge.LONE_WOLF) == anchor

    await _submit(session, peer, problem, Verdict.AC, T0 + timedelta(minutes=2), problem_set_id=set_id)
    await _full(session)
    assert ArenaBadge.LONE_WOLF not in await _badges(session, wolf)


async def _category(session: AsyncSession, problems: list[str]) -> str:
    """Create a category tagged on ``problems`` and return its id."""
    category_id = str(uuid.uuid4())
    await session.execute(
        arena_problem_categories.insert().values(
            id=category_id, name=f"Cat {category_id[:8]}", slug=f"cat-{category_id[:8]}", color="#6c757d"
        )
    )
    for problem_id in problems:
        await session.execute(
            arena_problem_category_map.insert().values(problem_id=problem_id, category_id=category_id)
        )
    return category_id


async def test_explorer_and_full_house_follow_the_current_taxonomy(session: AsyncSession) -> None:
    """Coverage is judged against today's categories: new vs. empty categories, disabled problems, retagging."""
    user, owner = await _new_user(session), await _new_user(session)
    problems = [await _new_problem(session, owner) for _ in range(6)]
    for problem_id in problems[:5]:
        await _category(session, [problem_id])
    subs = [await _submit(session, user, p, Verdict.AC, T0 + timedelta(minutes=i)) for i, p in enumerate(problems[:4])]
    await _full(session)
    held = await _badges(session, user)
    assert not {ArenaBadge.EXPLORER, ArenaBadge.FULL_HOUSE} & held  # 4 of 5 categories

    fifth = await _submit(session, user, problems[4], Verdict.AC, T0 + timedelta(minutes=4))
    await _full(session)
    assert await _anchor(session, user, ArenaBadge.EXPLORER) == fifth
    assert await _anchor(session, user, ArenaBadge.FULL_HOUSE) == fifth

    # An empty category does not interfere; a disabled problem still counts.
    await _category(session, [])
    await session.execute(arena_problems.update().where(arena_problems.c.id == problems[4]).values(enabled=False))
    await _full(session)
    assert {ArenaBadge.EXPLORER, ArenaBadge.FULL_HOUSE} <= await _badges(session, user)

    # A category that gains an unsolved problem revokes Full House but not Explorer.
    extra = await _category(session, [problems[5]])
    await _full(session)
    held = await _badges(session, user)
    assert ArenaBadge.EXPLORER in held
    assert ArenaBadge.FULL_HOUSE not in held

    # Solving it restores Full House, anchored to the AC that completes the cover.
    last = await _submit(session, user, problems[5], Verdict.AC, T0 + timedelta(minutes=9))
    await _full(session)
    assert await _anchor(session, user, ArenaBadge.FULL_HOUSE) == last
    assert extra and subs


async def test_lone_wolf_ignores_a_tied_ac_judgment_that_lost_the_tiebreak(session: AsyncSession) -> None:
    """A peer's AC judgment that ties with a later WA (higher id) is not their active result."""
    wolf, peer = await _new_user(session), await _new_user(session)
    problem = await _new_problem(session, wolf)
    set_id = await _new_problem_set(session, [problem], members=[wolf, peer])
    anchor = await _submit(session, wolf, problem, Verdict.AC, T0, problem_set_id=set_id)
    peer_sub = await _submit(session, peer, problem, Verdict.AC, T0 + timedelta(minutes=1), problem_set_id=set_id)
    await session.execute(
        arena_submission_judgments.insert().values(
            id="ffffffff-ffff-ffff-ffff-ffffffffffff",
            submission_id=peer_sub,
            status=JudgmentStatus.DONE.value,
            autojudge_verdict=Verdict.WA.value,
            final_verdict=Verdict.WA.value,
            finished_at=T0 + timedelta(minutes=1),
            created_at=T0 + timedelta(minutes=1),
        )
    )
    await _full(session)
    assert await _anchor(session, wolf, ArenaBadge.LONE_WOLF) == anchor


async def test_flawless_anchors_on_the_same_problem_as_full_clear(session: AsyncSession) -> None:
    """Judgments finishing out of submission order: FLAWLESS and FULL_CLEAR pick the same anchor."""
    user = await _new_user(session)
    p1, p2 = await _new_problem(session, user), await _new_problem(session, user)
    await _new_problem_set(session, [p1, p2], members=[user])
    first = await _submit(session, user, p1, Verdict.AC, T0)
    await _submit(session, user, p2, Verdict.AC, T0 + timedelta(minutes=1))
    # p1's judgment completed last, so FULL_CLEAR treats p1 as the completing solve.
    await session.execute(
        update(arena_problem_solvers)
        .where(arena_problem_solvers.c.problem_id == p1)
        .values(solved_at=T0 + timedelta(hours=1))
    )
    await _full(session)
    assert await _anchor(session, user, ArenaBadge.FULL_CLEAR) == first
    assert await _anchor(session, user, ArenaBadge.FLAWLESS) == first


async def _daily_acs(session: AsyncSession, user: str, days: int) -> list[str]:
    """Submit one AC per consecutive day and return the submission ids."""
    return [await _submit(session, user, str(uuid.uuid4()), Verdict.AC, T0 + timedelta(days=i)) for i in range(days)]


async def _lose_ac(session: AsyncSession, submission_id: str) -> None:
    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id == submission_id)
        .values(final_verdict=Verdict.WA.value)
    )


@pytest.mark.parametrize(
    ("length", "badge", "lower"),
    [(100, ArenaBadge.STRIKE_100, ArenaBadge.STRIKE_30), (365, ArenaBadge.STRIKE_365, ArenaBadge.STRIKE_100)],
)
async def test_long_strikes_threshold_revocation_and_lower_levels(
    session: AsyncSession, length: int, badge: ArenaBadge, lower: ArenaBadge
) -> None:
    """N-1 days do not earn; N do, anchored to day N; a lost essential day revokes only that level."""
    user = await _new_user(session)
    subs = await _daily_acs(session, user, length - 1)
    await _full(session)
    held = await _badges(session, user)
    assert badge not in held
    assert lower in held

    subs.append(await _submit(session, user, str(uuid.uuid4()), Verdict.AC, T0 + timedelta(days=length - 1)))
    await _full(session)
    assert await _anchor(session, user, badge) == subs[-1]
    assert lower in await _badges(session, user)

    # A later pause does not undo the achievement.
    await _submit(session, user, str(uuid.uuid4()), Verdict.AC, T0 + timedelta(days=length + 60))
    await _full(session)
    assert badge in await _badges(session, user)

    # Losing the only AC of an essential day breaks the run.
    await _lose_ac(session, subs[length // 2])
    await _full(session)
    held = await _badges(session, user)
    assert badge not in held
    assert lower in held
