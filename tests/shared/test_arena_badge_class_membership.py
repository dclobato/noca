#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Set badges require a currently ACTIVE membership in the set's class.

Set problems are also in the public catalogue, so solving them there must not
clear a set the user was never assigned (issue #276). The submission-ranked set
badges likewise drop a member who was later removed from the class.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ArenaBadge, ArenaClassMembershipStatus, Verdict
from shared.services.arena_badges import compute_badge_awards
from tests.shared.test_arena_new_badges_service import (
    _WEEKDAY_NOON,
    _badges,
    _new_problem,
    _new_problem_set,
    _new_user,
    _set_membership,
    _submit,
)

pytestmark = pytest.mark.asyncio


async def _solve_all(session: AsyncSession, user_id: str, problems: list[str]) -> None:
    """Accept one catalogue submission per problem, a minute apart."""
    for index, problem in enumerate(problems):
        await _submit(session, user_id, problem, Verdict.AC, _WEEKDAY_NOON + timedelta(minutes=index))


async def test_full_clear_requires_class_membership(session: AsyncSession) -> None:
    """Solving a set's problems in the catalogue without any membership earns nothing."""
    owner = await _new_user(session)
    outsider = await _new_user(session)
    problems = [await _new_problem(session, owner) for _ in range(2)]
    await _new_problem_set(session, problems)
    await _solve_all(session, outsider, problems)

    await compute_badge_awards(session, full_reconcile=True)

    assert ArenaBadge.FULL_CLEAR not in await _badges(session, outsider)


async def test_full_clear_ignores_sets_of_another_class(session: AsyncSession) -> None:
    """A member of one class does not clear a set that belongs to a different class."""
    owner = await _new_user(session)
    student = await _new_user(session)
    own_problems = [await _new_problem(session, owner) for _ in range(2)]
    other_problems = [await _new_problem(session, owner) for _ in range(2)]
    await _new_problem_set(session, own_problems, members=[student])
    await _new_problem_set(session, other_problems)
    await _solve_all(session, student, other_problems)

    await compute_badge_awards(session, full_reconcile=True)

    assert ArenaBadge.FULL_CLEAR not in await _badges(session, student)


async def test_full_clear_for_an_active_member(session: AsyncSession) -> None:
    """An ACTIVE member who solves every problem of the class's set earns FULL_CLEAR."""
    owner = await _new_user(session)
    student = await _new_user(session)
    problems = [await _new_problem(session, owner) for _ in range(2)]
    await _new_problem_set(session, problems, members=[student])
    await _solve_all(session, student, problems)

    await compute_badge_awards(session, full_reconcile=True)

    assert ArenaBadge.FULL_CLEAR in await _badges(session, student)


async def test_full_clear_is_revoked_when_the_membership_is_removed(session: AsyncSession) -> None:
    """Only the latest membership status counts; a later REMOVED revokes on the full pass."""
    owner = await _new_user(session)
    student = await _new_user(session)
    class_id = str(uuid.uuid4())
    problems = [await _new_problem(session, owner) for _ in range(2)]
    await _new_problem_set(session, problems, members=[student], class_id=class_id)
    await _solve_all(session, student, problems)
    await compute_badge_awards(session, full_reconcile=True)
    assert ArenaBadge.FULL_CLEAR in await _badges(session, student)

    await _set_membership(
        session,
        class_id,
        student,
        ArenaClassMembershipStatus.REMOVED,
        on=_WEEKDAY_NOON.date() + timedelta(days=1),
    )
    await compute_badge_awards(session, full_reconcile=True)

    assert ArenaBadge.FULL_CLEAR not in await _badges(session, student)


async def test_first_to_hand_in_skips_a_removed_member(session: AsyncSession) -> None:
    """A removed member's earlier hand-in no longer wins; the next active member does."""
    removed = await _new_user(session)
    active = await _new_user(session)
    class_id = str(uuid.uuid4())
    problem = str(uuid.uuid4())
    problem_set = await _new_problem_set(session, [problem], members=[removed, active], class_id=class_id)
    await _submit(session, removed, problem, Verdict.AC, _WEEKDAY_NOON, problem_set_id=problem_set)
    await _submit(
        session, active, problem, Verdict.AC, _WEEKDAY_NOON + timedelta(minutes=1), problem_set_id=problem_set
    )
    await _set_membership(
        session, class_id, removed, ArenaClassMembershipStatus.REMOVED, on=_WEEKDAY_NOON.date() + timedelta(days=1)
    )

    await compute_badge_awards(session, full_reconcile=True)

    assert ArenaBadge.FIRST_TO_HAND_IN not in await _badges(session, removed)
    assert ArenaBadge.FIRST_TO_HAND_IN in await _badges(session, active)


async def test_almost_late_skips_a_removed_member(session: AsyncSession) -> None:
    """A removed member's last on-time AC no longer wins; the latest active member does."""
    active = await _new_user(session)
    removed = await _new_user(session)
    class_id = str(uuid.uuid4())
    problem = str(uuid.uuid4())
    deadline = _WEEKDAY_NOON + timedelta(hours=1)
    problem_set = await _new_problem_set(
        session, [problem], deadline=deadline, members=[active, removed], class_id=class_id
    )
    await _submit(session, active, problem, Verdict.AC, _WEEKDAY_NOON, problem_set_id=problem_set)
    await _submit(
        session, removed, problem, Verdict.AC, _WEEKDAY_NOON + timedelta(minutes=30), problem_set_id=problem_set
    )
    await _set_membership(
        session, class_id, removed, ArenaClassMembershipStatus.REMOVED, on=_WEEKDAY_NOON.date() + timedelta(days=1)
    )

    await compute_badge_awards(session, full_reconcile=True, now=_WEEKDAY_NOON + timedelta(days=2))

    assert ArenaBadge.ALMOST_LATE not in await _badges(session, removed)
    assert ArenaBadge.ALMOST_LATE in await _badges(session, active)
