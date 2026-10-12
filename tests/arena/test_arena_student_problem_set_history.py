#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Regression tests for student problem-set dates and historical ratings."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from arena.services import arena_problem_set_service as sets
from arena.services import arena_student_problem_set_service as students
from arena.services.user_timezone_service import format_user_datetime
from shared.db_schema.arena import arena_problem_ratings, arena_problem_set_user_snapshots
from shared.enumerations import ArenaRole, Verdict
from shared.services.arena_problem_set_snapshots import snapshot_problem_set
from tests.arena.test_arena_student_problem_set_routes import (
    _build_app,
    _create_class,
    _create_problem,
    _create_user,
    _enroll,
    _token,
)


async def _submit(
    session: AsyncSession,
    *,
    user_id: str,
    problem_id: str,
    set_id: str,
    verdict: Verdict,
    at: datetime,
) -> ArenaSubmission:
    """Create one set-tied submission with a terminal judgment."""
    submission = ArenaSubmission(
        id=str(uuid.uuid4()),
        user_id=user_id,
        problem_id=problem_id,
        problem_set_id=set_id,
        language_id=str(uuid.uuid4()),
        source_code="pass",
        source_hash="a" * 64,
        source_size_bytes=4,
        created_at=at,
    )
    session.add(submission)
    await session.flush()
    session.add(
        ArenaSubmissionJudgment(
            id=str(uuid.uuid4()),
            submission_id=submission.id,
            status="DONE",
            final_verdict=verdict.value,
            created_at=at,
        )
    )
    await session.flush()
    return submission


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_total", [True, False])
@pytest.mark.parametrize("verdict", [Verdict.AC, Verdict.WA, None])
async def test_closed_set_dates_and_ratings(session: AsyncSession, legacy_total: bool, verdict: Verdict | None) -> None:
    """Frozen results render dates and totals, including migrated and unattempted sets."""
    now = datetime.now(UTC)
    deadline = now - timedelta(hours=1)
    submitted_at = now - timedelta(days=1)
    teacher = await _create_user(
        session, name="Teacher", email="history-teacher@test.example", role=ArenaRole.ARENA_JUDGE
    )
    student = await _create_user(
        session, name="Student", email="history-student@test.example", role=ArenaRole.ARENA_USER
    )
    arena_class = await _create_class(session, teacher)
    await _enroll(session, arena_class.id, student.id)
    problem = await _create_problem(session, teacher, title="Historical problem")
    await session.execute(arena_problem_ratings.insert().values(problem_id=problem.id, rating=75))
    problem_set = await sets.create_problem_set(
        session, actor_id=teacher.id, actor_role=teacher.role, class_id=arena_class.id, name="Closed assignment"
    )
    await sets.add_problems_to_set(
        session, actor_id=teacher.id, actor_role=teacher.role, set_id=problem_set.id, refs=[problem.id]
    )
    await sets.set_problem_set_schedule(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=problem_set.id,
        starts_on=now - timedelta(days=3),
        deadline=deadline,
        now=now - timedelta(days=4),
    )
    if verdict is not None:
        for at in (submitted_at, submitted_at + timedelta(minutes=1)):
            await _submit(
                session,
                user_id=student.id,
                problem_id=problem.id,
                set_id=problem_set.id,
                verdict=verdict,
                at=at,
            )
    await snapshot_problem_set(session, set_id=problem_set.id, now=deadline)
    if not legacy_total:
        # The history migration populated result rows without legacy user totals.
        await session.execute(
            delete(arena_problem_set_user_snapshots).where(
                arena_problem_set_user_snapshots.c.problem_set_id == problem_set.id
            )
        )
    if verdict == Verdict.WA:
        # A newer live verdict must not change the frozen verdict or its date.
        await _submit(
            session,
            user_id=student.id,
            problem_id=problem.id,
            set_id=problem_set.id,
            verdict=Verdict.AC,
            at=submitted_at + timedelta(minutes=2),
        )
    # Current difficulty must not replace the captured difficulty.
    await session.execute(
        arena_problem_ratings.update().where(arena_problem_ratings.c.problem_id == problem.id).values(rating=90)
    )
    await session.commit()
    await session.refresh(problem_set)

    detail = await students.get_student_problem_set_detail(
        session, actor_id=student.id, actor_role=student.role, set_id=problem_set.id, now=now
    )
    expected_rating = 75 if verdict == Verdict.AC else 0
    assert detail.snapshot_available is True
    assert detail.user_snapshot_rating == expected_rating
    assert detail.problems[0].best_verdict == (verdict.value if verdict else None)
    actual_at = detail.problems[0].best_verdict_at
    if verdict is None:
        assert actual_at is None
    else:
        assert actual_at is not None
        assert actual_at.replace(tzinfo=UTC) == submitted_at

    app = _build_app(session)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, student)},
    ) as client:
        response = await client.get(f"/classes/{arena_class.id}/my-problem-sets/{problem_set.id}")

    assert response.status_code == 200
    assert "Rating computation is pending" not in response.text
    assert f"<strong>{expected_rating}</strong>" in response.text
    if verdict is not None:
        assert format_user_datetime(submitted_at, student) in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("old_status", ["SUPERSEDED", "DONE"])
async def test_submitted_at_uses_active_judgment(session: AsyncSession, frozen: bool, old_status: str) -> None:
    """A WA rejudged as RE must not supply the date for a subsequent WA."""
    now = datetime.now(UTC)
    first_at = now - timedelta(days=1)
    second_at = first_at + timedelta(minutes=2)
    teacher = await _create_user(
        session, name="Teacher", email="rejudge-teacher@test.example", role=ArenaRole.ARENA_JUDGE
    )
    student = await _create_user(
        session, name="Student", email="rejudge-student@test.example", role=ArenaRole.ARENA_USER
    )
    arena_class = await _create_class(session, teacher)
    await _enroll(session, arena_class.id, student.id)
    problem = await _create_problem(session, teacher, title="Rejudged problem")
    problem_set = await sets.create_problem_set(
        session, actor_id=teacher.id, actor_role=teacher.role, class_id=arena_class.id, name="Rejudged assignment"
    )
    await sets.add_problems_to_set(
        session, actor_id=teacher.id, actor_role=teacher.role, set_id=problem_set.id, refs=[problem.id]
    )
    await sets.set_problem_set_schedule(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=problem_set.id,
        starts_on=now - timedelta(days=3),
        deadline=now - timedelta(hours=1) if frozen else now + timedelta(hours=1),
        now=now - timedelta(days=4),
    )
    first = await _submit(
        session,
        user_id=student.id,
        problem_id=problem.id,
        set_id=problem_set.id,
        verdict=Verdict.WA,
        at=first_at,
    )
    old = await session.scalar(select(ArenaSubmissionJudgment).where(ArenaSubmissionJudgment.submission_id == first.id))
    assert old is not None
    old.status = old_status
    session.add(
        ArenaSubmissionJudgment(
            id=str(uuid.uuid4()),
            submission_id=first.id,
            status="DONE",
            final_verdict=Verdict.RE.value,
            created_at=first_at + timedelta(minutes=1),
        )
    )
    await _submit(
        session,
        user_id=student.id,
        problem_id=problem.id,
        set_id=problem_set.id,
        verdict=Verdict.WA,
        at=second_at,
    )
    if frozen:
        await snapshot_problem_set(session, set_id=problem_set.id, now=now - timedelta(hours=1))
    await session.commit()
    await session.refresh(problem_set)

    detail = await students.get_student_problem_set_detail(
        session, actor_id=student.id, actor_role=student.role, set_id=problem_set.id, now=now
    )

    assert detail.problems[0].best_verdict == Verdict.WA.value
    actual_at = detail.problems[0].best_verdict_at
    assert actual_at is not None
    assert actual_at.replace(tzinfo=UTC) == second_at
