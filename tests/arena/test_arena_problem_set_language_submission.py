#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The submission service enforces a problem set's language policy (issue #316)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_submissions import ArenaSubmission
from arena.services.arena_problem_set_language_service import update_language_policy
from arena.services.submission_service import ArenaSubmissionServiceError, create_arena_submission
from shared.db_schema.arena import (
    arena_problem_ratings,
    arena_problem_tried,
    arena_submission_judgments,
    arena_submissions,
)
from shared.enumerations import ArenaRole
from tests.arena.test_arena_problem_set_service import (
    NOW,
    _enroll,
    _make_class,
    _make_language,
    _make_problem,
    _make_user,
)
from tests.arena.test_arena_problem_set_submission import _scheduled_set


@pytest.fixture(autouse=True)
def _freeze_now(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin submission_service's ``datetime.now`` so the accepting window is stable."""

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return NOW if tz is None else NOW.astimezone(tz)

    import arena.services.submission_service as module

    monkeypatch.setattr(module, "datetime", _FrozenDateTime)


async def _scene(session: AsyncSession, *, student_role: ArenaRole = ArenaRole.ARENA_USER):
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session, role=student_role)
    allowed = await _make_language(session)
    other = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    set_id = await _scheduled_set(
        session,
        teacher,
        arena_class,
        problem,
        start=NOW - timedelta(days=1),
        deadline=NOW + timedelta(days=1),
        now=NOW - timedelta(days=2),
    )
    await update_language_policy(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=arena_class.id,
        set_id=set_id,
        mode="SELECTED",
        language_ids=[allowed.id],
        now=NOW,
    )
    return student, problem, allowed, other, set_id, (teacher, arena_class)


async def _submit(session: AsyncSession, student, problem, language, set_id: str | None, **kw):
    return await create_arena_submission(
        session=session,
        user_id=student.id,
        problem_id=problem.id,
        language_id=language.id,
        source_code="print(1)\n",
        problem_set_id=set_id,
        **kw,
    )


async def _effects(session: AsyncSession, problem_id: str) -> tuple[int, int, int, int | None]:
    submissions = await session.scalar(
        select(func.count()).select_from(arena_submissions).where(arena_submissions.c.problem_id == problem_id)
    )
    judgments = await session.scalar(select(func.count()).select_from(arena_submission_judgments))
    tried = await session.scalar(
        select(func.count()).select_from(arena_problem_tried).where(arena_problem_tried.c.problem_id == problem_id)
    )
    total = await session.scalar(
        select(arena_problem_ratings.c.total_submissions).where(arena_problem_ratings.c.problem_id == problem_id)
    )
    return int(submissions or 0), int(judgments or 0), int(tried or 0), total


@pytest.mark.asyncio
async def test_an_allowed_language_is_accepted(session: AsyncSession) -> None:
    student, problem, allowed, _other, set_id, _ = await _scene(session)
    result = await _submit(session, student, problem, allowed, set_id)
    stored = await session.get(ArenaSubmission, result.submission.id)
    assert stored is not None
    assert stored.problem_set_id == set_id


@pytest.mark.asyncio
async def test_a_disallowed_language_is_refused_without_any_effect(session: AsyncSession) -> None:
    student, problem, _allowed, other, set_id, _ = await _scene(session)
    before = await _effects(session, problem.id)
    with pytest.raises(ArenaSubmissionServiceError, match="not allowed in this problem set"):
        await _submit(session, student, problem, other, set_id)
    assert await _effects(session, problem.id) == before


@pytest.mark.asyncio
async def test_staff_rate_limit_bypass_does_not_bypass_the_policy(session: AsyncSession) -> None:
    student, problem, _allowed, other, set_id, _ = await _scene(session, student_role=ArenaRole.ARENA_ADMIN)
    with pytest.raises(ArenaSubmissionServiceError, match="not allowed"):
        await _submit(session, student, problem, other, set_id, bypass_rate_limit=True)


@pytest.mark.asyncio
async def test_free_practice_ignores_the_set_policy(session: AsyncSession) -> None:
    student, problem, _allowed, other, _set_id, _ = await _scene(session)
    result = await _submit(session, student, problem, other, None)
    assert result.submission.problem_set_id is None


@pytest.mark.asyncio
async def test_a_retired_problem_still_enforces_the_policy_on_its_mandatory_tie(session: AsyncSession) -> None:
    student, problem, allowed, other, set_id, _ = await _scene(session)
    problem.enabled = False
    await session.flush()
    with pytest.raises(ArenaSubmissionServiceError, match="not allowed"):
        await _submit(session, student, problem, other, set_id)
    assert (await _submit(session, student, problem, allowed, set_id)).submission.problem_set_id == set_id


@pytest.mark.asyncio
async def test_a_policy_change_keeps_earlier_tied_submissions(session: AsyncSession) -> None:
    student, problem, allowed, other, set_id, (teacher, arena_class) = await _scene(session)
    earlier = await _submit(session, student, problem, allowed, set_id)
    await update_language_policy(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=arena_class.id,
        set_id=set_id,
        mode="SELECTED",
        language_ids=[other.id],
        now=NOW,
    )
    stored = await session.get(ArenaSubmission, earlier.submission.id)
    assert stored is not None
    assert (stored.problem_set_id, stored.language_id) == (set_id, allowed.id)
    with pytest.raises(ArenaSubmissionServiceError, match="not allowed"):
        await _submit(session, student, problem, allowed, set_id)
