#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Service tests for the per-problem-set language policy (issue #316)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problem_sets import ArenaProblemSet
from arena.services import arena_problem_set_service as svc
from arena.services.arena_problem_set_language_service import (
    is_problem_set_closed,
    load_language_policy,
    manage_language_context,
    submission_language_choices,
    update_language_policy,
)
from arena.services.arena_problem_set_reopen_service import reopen_problem_set
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
    ArenaProblemSetValidationError,
)
from shared.db_schema.arena import arena_problem_set_languages
from shared.enumerations import ArenaProblemSetLanguageMode, ArenaRole
from tests.arena.test_arena_problem_set_service import NOW, _make_class, _make_language, _make_user

ALL = ArenaProblemSetLanguageMode.ALL
SELECTED = ArenaProblemSetLanguageMode.SELECTED


async def _scene(session: AsyncSession, *, deadline_in: timedelta | None = timedelta(days=3)):
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    arena_class = await _make_class(session, teacher)
    problem_set = await svc.create_problem_set(
        session, actor_id=teacher.id, actor_role=teacher.role, class_id=arena_class.id, name="PS"
    )
    if deadline_in is not None:
        problem_set.deadline = NOW + deadline_in
        await session.flush()
    return teacher, arena_class, problem_set


async def _update(session: AsyncSession, actor, arena_class, problem_set, mode: str, ids: list[str], **kw):
    return await update_language_policy(
        session,
        actor_id=actor.id,
        actor_role=actor.role,
        class_id=kw.get("class_id", arena_class.id),
        set_id=problem_set.id,
        mode=mode,
        language_ids=ids,
        now=kw.get("now", NOW),
    )


async def _stored_ids(session: AsyncSession, set_id: str) -> set[str]:
    rows = await session.scalars(
        select(arena_problem_set_languages.c.language_id).where(arena_problem_set_languages.c.problem_set_id == set_id)
    )
    return set(rows)


@pytest.mark.asyncio
async def test_a_new_set_accepts_all_and_follows_languages_activated_later(session: AsyncSession) -> None:
    _teacher, _class, problem_set = await _scene(session)
    policy = await load_language_policy(session, problem_set.id)
    assert policy.mode is ALL
    later = await _make_language(session)
    assert (await load_language_policy(session, problem_set.id)).allows(later.id)
    choices = await submission_language_choices(session, problem_set_id=problem_set.id)
    assert choices.accepts_all
    assert all(option.set_allowed for option in choices.options)


@pytest.mark.asyncio
async def test_a_selection_is_saved_normalised_and_ignores_new_languages(session: AsyncSession) -> None:
    teacher, arena_class, problem_set = await _scene(session)
    first = await _make_language(session)
    second = await _make_language(session)
    await _update(session, teacher, arena_class, problem_set, "SELECTED", [first.id, f" {first.id} ", "", second.id])

    policy = await load_language_policy(session, problem_set.id)
    assert policy.mode is SELECTED
    assert policy.selected_ids == {first.id, second.id}
    later = await _make_language(session)
    assert not policy.allows(later.id)
    context = await manage_language_context(session, problem_set.id)
    assert {row.id for row in context.rows if row.selected} == {first.id, second.id}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "ids", "message"),
    [
        ("SELECTED", [], "at least one language"),
        ("SELECTED", ["no-such-language"], "does not exist"),
        ("SOMETIMES", [], "valid language mode"),
    ],
)
async def test_invalid_requests_write_nothing(session: AsyncSession, mode: str, ids: list[str], message: str) -> None:
    teacher, arena_class, problem_set = await _scene(session)
    kept = await _make_language(session)
    await _update(session, teacher, arena_class, problem_set, "SELECTED", [kept.id])

    with pytest.raises(ArenaProblemSetValidationError, match=message):
        await _update(session, teacher, arena_class, problem_set, mode, ids)
    assert await _stored_ids(session, problem_set.id) == {kept.id}


@pytest.mark.asyncio
async def test_a_selection_of_only_inactive_languages_is_refused(session: AsyncSession) -> None:
    teacher, arena_class, problem_set = await _scene(session)
    language = await _make_language(session)
    language.active = False
    await session.flush()
    with pytest.raises(ArenaProblemSetValidationError, match="active language"):
        await _update(session, teacher, arena_class, problem_set, "SELECTED", [language.id])


@pytest.mark.asyncio
async def test_switching_back_to_all_clears_the_selection(session: AsyncSession) -> None:
    teacher, arena_class, problem_set = await _scene(session)
    language = await _make_language(session)
    await _update(session, teacher, arena_class, problem_set, "SELECTED", [language.id])
    await _update(session, teacher, arena_class, problem_set, "ALL", [language.id])
    assert (await load_language_policy(session, problem_set.id)).mode is ALL
    assert await _stored_ids(session, problem_set.id) == set()


@pytest.mark.asyncio
async def test_only_the_teacher_or_an_admin_may_change_it(session: AsyncSession) -> None:
    _teacher, arena_class, problem_set = await _scene(session)
    other = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN)
    language = await _make_language(session)
    with pytest.raises(ArenaProblemSetPermissionError):
        await _update(session, other, arena_class, problem_set, "SELECTED", [language.id])
    await _update(session, admin, arena_class, problem_set, "SELECTED", [language.id])
    assert (await load_language_policy(session, problem_set.id)).mode is SELECTED


@pytest.mark.asyncio
async def test_a_set_addressed_through_another_class_is_not_found(session: AsyncSession) -> None:
    teacher, arena_class, problem_set = await _scene(session)
    other_class = await _make_class(session, teacher)
    with pytest.raises(ArenaProblemSetNotFoundError):
        await _update(session, teacher, arena_class, problem_set, "ALL", [], class_id=other_class.id)


@pytest.mark.asyncio
async def test_closed_sets_are_read_only_and_open_ones_editable(session: AsyncSession) -> None:
    teacher, arena_class, past = await _scene(session, deadline_in=-timedelta(minutes=1))
    with pytest.raises(ArenaProblemSetValidationError, match="closed"):
        await _update(session, teacher, arena_class, past, "ALL", [])

    _t, _c, frozen = await _scene(session)
    frozen.membership_frozen_at = NOW - timedelta(minutes=5)
    await session.flush()
    assert is_problem_set_closed(frozen, NOW)

    _t2, class_two, perpetual = await _scene(session, deadline_in=None)
    _t3, class_three, not_started = await _scene(session)
    not_started.starts_on = NOW + timedelta(days=1)
    await session.flush()
    for problem_set, owner_class, owner in ((perpetual, class_two, _t2), (not_started, class_three, _t3)):
        assert not is_problem_set_closed(problem_set, NOW)
        await _update(session, owner, owner_class, problem_set, "ALL", [])


@pytest.mark.asyncio
async def test_global_deactivation_leaves_no_option_and_reactivation_restores_it(session: AsyncSession) -> None:
    teacher, arena_class, problem_set = await _scene(session)
    language = await _make_language(session)
    await _update(session, teacher, arena_class, problem_set, "SELECTED", [language.id])

    language.active = False
    await session.flush()
    choices = await submission_language_choices(session, problem_set_id=problem_set.id)
    assert choices.none_available
    assert language.id not in {option.id for option in choices.options}
    context = await manage_language_context(session, problem_set.id)
    assert [(row.id, row.active, row.selected) for row in context.rows if row.id == language.id] == [
        (language.id, False, True)
    ]

    language.active = True
    await session.flush()
    choices = await submission_language_choices(session, problem_set_id=problem_set.id)
    assert choices.allowed_names == [language.name]


@pytest.mark.asyncio
async def test_reopening_keeps_the_policy_and_makes_it_editable_again(session: AsyncSession) -> None:
    teacher, arena_class, problem_set = await _scene(session)
    admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN)
    language = await _make_language(session)
    await _update(session, teacher, arena_class, problem_set, "SELECTED", [language.id])
    problem_set.deadline = NOW - timedelta(hours=1)
    problem_set.membership_frozen_at = NOW - timedelta(hours=1)
    await session.flush()

    await reopen_problem_set(
        session,
        actor_id=admin.id,
        actor_role=admin.role,
        set_id=problem_set.id,
        new_deadline=NOW + timedelta(days=2),
        now=NOW,
    )
    reopened = await session.get(ArenaProblemSet, problem_set.id)
    assert reopened is not None
    assert (await load_language_policy(session, problem_set.id)).selected_ids == {language.id}
    await _update(session, teacher, arena_class, reopened, "ALL", [])
