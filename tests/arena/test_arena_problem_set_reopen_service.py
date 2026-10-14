#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the administrator-only reopening of closed Arena problem sets."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value
from test_arena_problem_set_service import (
    NOW,
    _accepting_set,
    _enroll,
    _make_class,
    _make_language,
    _make_problem,
    _make_user,
    _submit,
)

from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import arena_problem_set_service as svc
from arena.services import arena_problem_set_snapshot_service as snap
from arena.services.arena_problem_set_reopen_service import reopen_problem_set
from shared.db_schema.arena import (
    arena_badge_cycle_state,
    arena_problem_set_membership_snapshots,
    arena_problem_set_problem_snapshots,
    arena_problem_set_problems,
    arena_problem_set_result_snapshots,
    arena_problem_set_user_snapshots,
    arena_problem_set_verdict_count_snapshots,
    arena_problem_sets,
    arena_similarity_pairs,
    arena_similarity_runs,
)
from shared.db_schema.arena.arena_badge_cycle_state import BADGE_CYCLE_STATE_ID
from shared.enumerations import ArenaRole, Verdict

LATER = NOW + timedelta(days=3)


async def _closed_set(session: AsyncSession) -> tuple[ArenaUser, ArenaUser, str, ArenaUser]:
    """Create a snapshotted, closed set with one AC submission.

    Returns:
        tuple: The teacher, an administrator, the set id, and the student who
        solved its only problem.
    """
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN)
    student = await _make_user(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    language = await _make_language(session)
    problem = await _make_problem(session, teacher, rating=100)
    set_id = await _accepting_set(session, teacher, arena_class, problems=[problem])
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.AC)
    await snap.snapshot_problem_set(session, set_id=set_id, now=NOW)
    await session.execute(
        update(arena_problem_sets).where(arena_problem_sets.c.id == set_id).values(deadline=NOW - timedelta(hours=1))
    )
    return teacher, admin, set_id, student


async def _count(session: AsyncSession, table, set_id: str) -> int:
    return int(
        await session.scalar(select(func.count()).select_from(table).where(table.c.problem_set_id == set_id)) or 0
    )


async def _counts_marker(session: AsyncSession, set_id: str) -> datetime | None:
    """Read the set's verdict-counts marker, None while it has no counts."""
    return await session.scalar(
        select(arena_problem_sets.c.verdict_counts_frozen_at).where(arena_problem_sets.c.id == set_id)
    )


@pytest.mark.asyncio
async def test_reopen_discards_snapshots_and_sets_deadline(session: AsyncSession) -> None:
    _teacher, admin, set_id, _student = await _closed_set(session)
    assert await _count(session, arena_problem_set_membership_snapshots, set_id) == 1

    result = await reopen_problem_set(
        session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=LATER, now=NOW
    )

    assert result.discarded == {
        "similarity_pairs": 0,
        "similarity_run": 0,
        "verdict_counts": 1,
        "result": 1,
        "problem": 1,
        "user": 1,
        "membership": 1,
    }
    for table in (
        arena_problem_set_verdict_count_snapshots,
        arena_problem_set_membership_snapshots,
        arena_problem_set_user_snapshots,
        arena_problem_set_problem_snapshots,
        arena_problem_set_result_snapshots,
    ):
        assert await _count(session, table, set_id) == 0
    row = (await session.execute(select(arena_problem_sets).where(arena_problem_sets.c.id == set_id))).one()
    assert row.membership_frozen_at is None
    assert row.verdict_counts_frozen_at is None
    assert row.closure_generation == 1
    assert row.deadline == LATER.replace(tzinfo=None) or row.deadline == LATER
    assert (
        await session.scalar(
            select(arena_badge_cycle_state.c.last_reconciled_at).where(
                arena_badge_cycle_state.c.id == BADGE_CYCLE_STATE_ID
            )
        )
        is None
    )


@pytest.mark.asyncio
async def test_reopen_discards_verdict_counts_and_the_next_closure_rewrites_them(session: AsyncSession) -> None:
    """A reopened set must not keep counts describing work it no longer contains."""
    _teacher, admin, set_id, student = await _closed_set(session)
    counts = await _count(session, arena_problem_set_verdict_count_snapshots, set_id)
    assert counts == 1  # one AC submission on the set's only problem

    await reopen_problem_set(
        session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=LATER, now=NOW
    )

    assert await _count(session, arena_problem_set_verdict_count_snapshots, set_id) == 0
    assert await _counts_marker(session, set_id) is None

    # The student attempts the problem again under the new deadline, so the next
    # closure must count both attempts rather than only the discarded one.
    language = await _make_language(session)
    problem = (
        await session.execute(
            select(arena_problem_set_problems.c.problem_id).where(arena_problem_set_problems.c.problem_set_id == set_id)
        )
    ).scalar_one()
    await _submit(
        session,
        user=student,
        problem=await session.get(ArenaProblem, problem),
        language=language,
        set_id=set_id,
        verdict=Verdict.WA,
    )
    await snap.snapshot_problem_set(session, set_id=set_id, now=LATER)

    frozen = (
        await session.execute(
            select(
                arena_problem_set_verdict_count_snapshots.c.final_verdict,
                arena_problem_set_verdict_count_snapshots.c.submission_count,
            ).where(arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_id)
        )
    ).all()
    assert sorted((row.final_verdict, row.submission_count) for row in frozen) == [
        (Verdict.AC.value, 1),
        (Verdict.WA.value, 1),
    ]
    assert await _counts_marker(session, set_id) is not None


@pytest.mark.asyncio
async def test_reopen_requires_administrator(session: AsyncSession) -> None:
    teacher, _admin, set_id, _student = await _closed_set(session)
    with pytest.raises(svc.ArenaProblemSetPermissionError):
        await reopen_problem_set(
            session, actor_id=teacher.id, actor_role=teacher.role, set_id=set_id, new_deadline=LATER, now=NOW
        )
    assert await _count(session, arena_problem_set_membership_snapshots, set_id) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [timedelta(0), timedelta(hours=-1)])
async def test_reopen_rejects_deadline_not_in_future(session: AsyncSession, offset: timedelta) -> None:
    _teacher, admin, set_id, _student = await _closed_set(session)
    with pytest.raises(svc.ArenaProblemSetValidationError, match="future"):
        await reopen_problem_set(
            session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=NOW + offset, now=NOW
        )
    assert await _count(session, arena_problem_set_membership_snapshots, set_id) == 1


@pytest.mark.asyncio
async def test_reopen_rejects_deadline_after_class_end(session: AsyncSession) -> None:
    _teacher, admin, set_id, _student = await _closed_set(session)
    with pytest.raises(svc.ArenaProblemSetValidationError, match="class end"):
        await reopen_problem_set(
            session,
            actor_id=admin.id,
            actor_role=admin.role,
            set_id=set_id,
            new_deadline=NOW + timedelta(days=90),
            now=NOW,
        )


@pytest.mark.asyncio
async def test_reopen_rejects_open_set(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN)
    arena_class = await _make_class(session, teacher)
    problem = await _make_problem(session, teacher)
    set_id = await _accepting_set(session, teacher, arena_class, problems=[problem])
    with pytest.raises(svc.ArenaProblemSetValidationError, match="closed"):
        await reopen_problem_set(
            session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=LATER, now=NOW
        )


@pytest.mark.asyncio
async def test_reopen_allows_elapsed_set_without_snapshots(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN)
    arena_class = await _make_class(session, teacher)
    problem = await _make_problem(session, teacher)
    set_id = await _accepting_set(session, teacher, arena_class, problems=[problem])
    await session.execute(
        update(arena_problem_sets).where(arena_problem_sets.c.id == set_id).values(deadline=NOW - timedelta(hours=1))
    )
    result = await reopen_problem_set(
        session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=LATER, now=NOW
    )
    assert sum(result.discarded.values()) == 0


@pytest.mark.asyncio
async def test_reopen_rejects_history_of_purged_problem(session: AsyncSession) -> None:
    _teacher, admin, set_id, _student = await _closed_set(session)
    await session.execute(update(arena_problem_set_membership_snapshots).values(problem_id=None))
    with pytest.raises(svc.ArenaProblemSetValidationError, match="purged"):
        await reopen_problem_set(
            session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=LATER, now=NOW
        )
    assert await _count(session, arena_problem_set_result_snapshots, set_id) == 1


@pytest.mark.asyncio
async def test_teacher_schedule_message_points_to_administrator(session: AsyncSession) -> None:
    teacher, _admin, set_id, _student = await _closed_set(session)
    with pytest.raises(svc.ArenaProblemSetValidationError, match="Only an administrator"):
        await svc.update_problem_set_schedule(
            session,
            actor_id=teacher.id,
            actor_role=teacher.role,
            set_id=set_id,
            starts_on=None,
            deadline=LATER,
            now=NOW,
        )


@pytest.mark.asyncio
async def test_stale_schedule_edit_does_not_restore_freeze_after_reopen(session: AsyncSession) -> None:
    """A set loaded before a reopen must not write its old freeze back."""
    teacher, admin, set_id, _student = await _closed_set(session)
    stale = await session.get(ArenaProblemSet, set_id)
    assert stale is not None
    stale.membership_frozen_at = None  # loaded as an elapsed set the worker has not frozen yet
    await session.flush()
    deadline, starts_on = stale.deadline, stale.starts_on
    await reopen_problem_set(
        session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=LATER, now=NOW
    )
    # Simulate the stale identity-map state the other request still holds.
    set_committed_value(stale, "deadline", deadline)
    set_committed_value(stale, "membership_frozen_at", NOW)

    updated = await svc.update_problem_set_details(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=set_id,
        description="notes",
        starts_on=starts_on,
        deadline=LATER,
        now=NOW,
    )

    assert updated.membership_frozen_at is None
    assert updated.description == "notes"


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshotted", [False, True])
@pytest.mark.parametrize("same_minute", [False, True])
async def test_stale_notes_form_cannot_close_reopened_set(
    session: AsyncSession, snapshotted: bool, same_minute: bool
) -> None:
    """Reject the old form's deadline after another session reopens the set."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN)
    arena_class = await _make_class(session, teacher)
    problem = await _make_problem(session, teacher)
    set_id = await _accepting_set(session, teacher, arena_class, problems=[problem])
    now = NOW + timedelta(seconds=30)
    old_deadline = NOW + timedelta(seconds=10) if same_minute else NOW - timedelta(hours=1)
    new_deadline = NOW + timedelta(seconds=50) if same_minute else LATER
    await session.execute(
        update(arena_problem_sets).where(arena_problem_sets.c.id == set_id).values(deadline=old_deadline)
    )
    if snapshotted:
        await snap.snapshot_problem_set(session, set_id=set_id, now=old_deadline)
    await session.commit()

    async with AsyncSession(bind=session.bind, expire_on_commit=False) as editor:
        stale = await editor.get(ArenaProblemSet, set_id)
        assert stale is not None
        starts_on, deadline = stale.starts_on, stale.deadline
        async with AsyncSession(bind=session.bind, expire_on_commit=False) as reopening:
            await reopen_problem_set(
                reopening, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=new_deadline, now=now
            )
            await reopening.commit()

        with pytest.raises(svc.ArenaProblemSetValidationError, match="Deadline must not be in the past"):
            await svc.update_problem_set_details(
                editor,
                actor_id=teacher.id,
                actor_role=teacher.role,
                set_id=set_id,
                description="Stale form notes",
                starts_on=starts_on,
                deadline=deadline,
                now=now,
            )
        await editor.rollback()

    async with AsyncSession(bind=session.bind) as check:
        row = (await check.execute(select(arena_problem_sets).where(arena_problem_sets.c.id == set_id))).one()
        assert svc._as_utc(row.deadline) == new_deadline
        assert row.membership_frozen_at is None
        assert row.description is None
        for table in (
            arena_problem_set_verdict_count_snapshots,
            arena_problem_set_membership_snapshots,
            arena_problem_set_user_snapshots,
            arena_problem_set_problem_snapshots,
            arena_problem_set_result_snapshots,
        ):
            assert await _count(check, table, set_id) == 0


@pytest.mark.asyncio
async def test_reopen_discards_the_similarity_run_and_pairs_and_advances_the_generation(
    session: AsyncSession,
) -> None:
    """The analysis of a closure does not survive it, and each closure has its own identity (#303)."""
    _teacher, admin, set_id, student = await _closed_set(session)
    membership = (
        await session.execute(
            select(arena_problem_set_membership_snapshots).where(
                arena_problem_set_membership_snapshots.c.problem_set_id == set_id
            )
        )
    ).one()
    other = await _make_user(session)
    await session.execute(
        arena_similarity_runs.insert().values(
            problem_set_id=set_id,
            status="completed",
            generation="0:previous",
            membership_frozen_at=NOW,
            started_at=NOW,
            finished_at=NOW,
            dolos_version="2.9.3",
            engine_adapter_version=1,
            engine_parameters={},
            analyzed_submission_count=2,
            unsupported_submission_count=0,
            uncomparable_submission_count=0,
        )
    )
    low, high = sorted((student.id, other.id))
    await session.execute(
        arena_similarity_pairs.insert().values(
            problem_set_id=set_id,
            problem_id=membership.snapshot_problem_key,
            user_low_id=low,
            user_high_id=high,
            score=1.0,
            submission_low_id="submission-low",
            submission_high_id="submission-high",
        )
    )

    result = await reopen_problem_set(
        session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=LATER, now=NOW
    )

    assert (result.discarded["similarity_pairs"], result.discarded["similarity_run"]) == (1, 1)
    assert await _count(session, arena_similarity_pairs, set_id) == 0
    assert await _count(session, arena_similarity_runs, set_id) == 0
    generation = arena_problem_sets.c.closure_generation
    assert await session.scalar(select(generation).where(arena_problem_sets.c.id == set_id)) == 1

    # Closing and reopening again keeps counting: no two closures share a generation.
    await session.execute(arena_problem_sets.update().where(arena_problem_sets.c.id == set_id).values(deadline=NOW))
    await snap.snapshot_problem_set(session, set_id=set_id, now=NOW)
    await reopen_problem_set(
        session, actor_id=admin.id, actor_role=admin.role, set_id=set_id, new_deadline=LATER, now=NOW
    )
    assert await session.scalar(select(generation).where(arena_problem_sets.c.id == set_id)) == 2
