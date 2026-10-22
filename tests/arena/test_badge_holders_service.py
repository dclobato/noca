#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the random, per-viewer sample of a badge's holders."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import badge_holders_service
from arena.services.badge_holders_service import (
    BADGE_HOLDER_SAMPLE_SIZE,
    badge_holder_share,
    format_share,
    sample_badge_holders,
)
from arena.services.profile_visibility import can_view_public_profile
from shared.db_schema.arena import arena_users
from shared.enumerations import ArenaBadge, ArenaRole
from tests.arena._badge_holder_helpers import (
    VISIBLE_CASES,
    anchor_submission,
    award,
    new_user,
    visibility_matrix,
)

USER = ArenaRole.ARENA_USER
ADMIN = ArenaRole.ARENA_ADMIN


@pytest.mark.asyncio
@pytest.mark.parametrize("population", [1, 199, 200, 201])
async def test_sample_size_is_min_of_limit_and_eligible_population(session: AsyncSession, population: int) -> None:
    submission_id = await anchor_submission(session)
    holders = await award(session, [new_user() for _ in range(population)], submission_id)
    # Holders of another badge must never leak into this badge's sample.
    await award(session, [new_user() for _ in range(3)], submission_id, ArenaBadge.ONE_SHOT)

    sample = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, USER)

    ids = [holder.user_id for holder in sample]
    assert len(ids) == min(BADGE_HOLDER_SAMPLE_SIZE, population)
    assert len(set(ids)) == len(ids)
    assert set(ids) <= {user.id for user in holders}


@pytest.mark.asyncio
@pytest.mark.parametrize(("eligible", "expected"), [(199, 199), (201, 200)])
async def test_visibility_is_filtered_before_the_limit(session: AsyncSession, eligible: int, expected: int) -> None:
    submission_id = await anchor_submission(session)
    visible = await award(session, [new_user() for _ in range(eligible)], submission_id)
    await award(session, [new_user(public_profile=False) for _ in range(50)], submission_id)

    sample = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, USER)

    # A hidden holder never takes a slot: the sample is full of visible holders.
    assert len(sample) == expected
    assert {holder.user_id for holder in sample} <= {user.id for user in visible}


@pytest.mark.asyncio
async def test_regular_viewer_sees_exactly_the_profiles_the_predicate_allows(session: AsyncSession) -> None:
    submission_id = await anchor_submission(session)
    matrix = visibility_matrix()
    await award(session, list(matrix.values()), submission_id)

    sample = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, USER)

    sampled = {holder.user_id for holder in sample}
    assert sampled == {matrix[label].id for label in VISIBLE_CASES}
    # The SQL filter and the profile route's predicate agree on every case.
    assert sampled == {
        user.id
        for user in matrix.values()
        if can_view_public_profile(
            ativo=user.ativo,
            public_profile=user.public_profile,
            ranking_visible=user.ranking_visible,
            date_of_birth=user.dta_nascimento,
            viewer_role=USER,
        )
    }


@pytest.mark.asyncio
async def test_admin_draws_from_every_holder(session: AsyncSession) -> None:
    submission_id = await anchor_submission(session)
    matrix = visibility_matrix()
    await award(session, list(matrix.values()), submission_id)

    sample = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, ADMIN)

    assert {holder.user_id for holder in sample} == {user.id for user in matrix.values()}


@pytest.mark.asyncio
async def test_admin_sample_keeps_the_limit(session: AsyncSession) -> None:
    submission_id = await anchor_submission(session)
    await award(session, [new_user() for _ in range(150)], submission_id)
    await award(session, [new_user(public_profile=False) for _ in range(60)], submission_id)

    sample = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, ADMIN)

    assert len({holder.user_id for holder in sample}) == BADGE_HOLDER_SAMPLE_SIZE


@pytest.mark.asyncio
async def test_display_name_follows_the_identity_policy(session: AsyncSession) -> None:
    submission_id = await anchor_submission(session)
    opted_in = new_user(full_name_public=True)
    pseudonymous = new_user()
    shielded = new_user(full_name_public=True, dta_nascimento=None)
    await award(session, [opted_in, pseudonymous, shielded], submission_id)

    names = {
        holder.user_id: holder.display_name
        for holder in await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, ADMIN)
    }

    assert names[opted_in.id] == opted_in.nome
    assert names[pseudonymous.id] == pseudonymous.username
    # Even an administrator gets the shielded user's handle, never the legal name.
    assert names[shielded.id] == shielded.username


@pytest.mark.asyncio
async def test_each_call_draws_again(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    submission_id = await anchor_submission(session)
    users = await award(session, [new_user() for _ in range(5)], submission_id)
    by_id = sorted(user.id for user in users)
    orders = iter([arena_users.c.id.asc(), arena_users.c.id.desc()])
    monkeypatch.setattr(badge_holders_service, "_random_order", lambda: next(orders))

    first = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, USER)
    second = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, USER)

    # Each call asks the database for a new ordering; nothing is reused.
    assert [holder.user_id for holder in first] == by_id
    assert [holder.user_id for holder in second] == list(reversed(by_id))


@pytest.mark.asyncio
async def test_avatar_revision_is_carried(session: AsyncSession) -> None:
    submission_id = await anchor_submission(session)
    user = new_user(avatar_revision=7)
    await award(session, [user], submission_id)

    [holder] = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, USER)

    assert holder.avatar_revision == 7


@pytest.mark.asyncio
async def test_sql_filter_alone_matches_the_predicate(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    submission_id = await anchor_submission(session)
    matrix = visibility_matrix()
    await award(session, list(matrix.values()), submission_id)
    # Disarm the Python re-check: the SQL must exclude hidden holders on its own,
    # or they would occupy slots before the limit.
    monkeypatch.setattr(badge_holders_service, "can_view_public_profile", lambda **_: True)

    sample = await sample_badge_holders(session, ArenaBadge.HELLO_WORLD, USER)

    assert {holder.user_id for holder in sample} == {matrix[label].id for label in VISIBLE_CASES}


@pytest.mark.asyncio
async def test_share_counts_every_holder_over_active_accounts(session: AsyncSession) -> None:
    submission_id = await anchor_submission(session)  # one active, badge-less owner
    await award(session, [new_user(), new_user(public_profile=False), new_user(dta_nascimento=None)], submission_id)
    session.add_all(new_user() for _ in range(4))  # active, no badge
    session.add(new_user(ativo=False))  # inactive, no badge: outside the denominator
    await session.commit()

    share = await badge_holder_share(session, ArenaBadge.HELLO_WORLD)

    # Hidden holders count too: 3 holders over 8 active accounts.
    assert share == pytest.approx(37.5)
    assert await badge_holder_share(session, ArenaBadge.ONE_SHOT) == 0.0


@pytest.mark.asyncio
async def test_share_is_capped_when_inactive_holders_outnumber_active_accounts(session: AsyncSession) -> None:
    submission_id = await anchor_submission(session)
    await award(session, [new_user(ativo=False) for _ in range(3)], submission_id)

    assert await badge_holder_share(session, ArenaBadge.HELLO_WORLD) == 100.0


@pytest.mark.asyncio
async def test_share_is_none_without_active_accounts(session: AsyncSession) -> None:
    assert await badge_holder_share(session, ArenaBadge.HELLO_WORLD) is None


@pytest.mark.parametrize(
    ("percent", "label"),
    [(0.0, "0.0%"), (0.01, "<0.1%"), (0.05, "0.1%"), (37.5, "37.5%"), (100.0, "100.0%")],
)
def test_format_share(percent: float, label: str) -> None:
    assert format_share(percent) == label
