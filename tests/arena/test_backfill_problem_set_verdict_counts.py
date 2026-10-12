#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Backfill preserves historical results and reports unrecoverable problem sets."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from arena_verdict_report_helpers import _rejudge
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_arena_class_full_report_service import (
    NOW,
    _enroll,
    _make_class,
    _make_language,
    _make_problem,
    _make_set,
    _make_user,
    _submit,
)

from scripts.arena import backfill_problem_set_verdict_counts as backfill
from shared.db_schema.arena import (
    arena_problem_set_membership_snapshots,
    arena_problem_set_verdict_count_snapshots,
    arena_problem_sets,
    arena_submissions,
)
from shared.enumerations import ArenaRole, Verdict
from shared.services.arena_problem_set_snapshots import snapshot_problem_set


async def _legacy_set(
    session: AsyncSession, verdicts: tuple[Verdict | None, ...], *, rejudge_to: Verdict | None = None
) -> tuple[str, str, str]:
    """Seed a frozen pre-upgrade set and return its set, student, and problem IDs."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    language = await _make_language(session)
    set_id = await _make_set(
        session, teacher, arena_class, name="Legacy", deadline=NOW - timedelta(days=1), problems=[problem]
    )
    for verdict in verdicts:
        submission = await _submit(
            session, user=student, problem=problem, language=language, set_id=set_id, verdict=verdict
        )
        if rejudge_to is not None:
            await _rejudge(session, submission.id, rejudge_to)
    await snapshot_problem_set(session, set_id=set_id, now=NOW)
    await session.execute(
        arena_problem_set_verdict_count_snapshots.delete().where(
            arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_id
        )
    )
    await session.execute(
        arena_problem_sets.update().where(arena_problem_sets.c.id == set_id).values(verdict_counts_frozen_at=None)
    )
    await session.commit()
    return set_id, student.id, problem.id


async def _counts(session: AsyncSession, set_id: str) -> dict[str, int]:
    """Read persisted counts for the single-student, single-problem fixture."""
    rows = await session.execute(
        select(arena_problem_set_verdict_count_snapshots).where(
            arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_id
        )
    )
    return {row.final_verdict: row.submission_count for row in rows}


@pytest.mark.asyncio
async def test_backfill_dry_run_rebuild_and_rerun(session: AsyncSession) -> None:
    """Dry-run previews actual row counts; a write counts attempts once and reruns skip it."""
    set_id, _student_id, _problem_id = await _legacy_set(
        session, (Verdict.AC, Verdict.WA, Verdict.WA, Verdict.PE, Verdict.CE, None)
    )
    preview = await backfill.backfill_verdict_counts(session, dry_run=True, set_id=set_id, now=NOW)
    assert preview.rebuilt[0].rows == 4
    assert await _counts(session, set_id) == {}
    assert (
        await session.scalar(
            select(arena_problem_sets.c.verdict_counts_frozen_at).where(arena_problem_sets.c.id == set_id)
        )
        is None
    )

    result = await backfill.backfill_verdict_counts(session, set_id=set_id, now=NOW)
    assert result.rebuilt[0].rows == preview.rebuilt[0].rows
    assert await _counts(session, set_id) == {"AC": 1, "WA": 2, "PE": 1, "CE": 1}
    assert (
        await session.scalar(
            select(arena_problem_sets.c.verdict_counts_frozen_at).where(arena_problem_sets.c.id == set_id)
        )
        is not None
    )
    assert (await backfill.backfill_verdict_counts(session, set_id=set_id)).outcomes == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdicts", [(), (None,), (Verdict.WA,)])
async def test_backfill_rejects_purged_problems_even_without_judged_results(
    session: AsyncSession, verdicts: tuple[Verdict | None, ...]
) -> None:
    set_id, _student_id, problem_id = await _legacy_set(session, verdicts)
    await session.execute(
        arena_problem_set_membership_snapshots.update()
        .where(arena_problem_set_membership_snapshots.c.problem_set_id == set_id)
        .values(problem_id=None)
    )
    await session.execute(arena_submissions.delete().where(arena_submissions.c.problem_set_id == set_id))
    await session.commit()

    result = await backfill.backfill_verdict_counts(session, set_id=set_id)
    assert result.rebuilt == ()
    assert problem_id in result.skipped[0].reason
    assert "purged" in result.skipped[0].reason
    assert await _counts(session, set_id) == {}
    assert (
        await session.scalar(
            select(arena_problem_sets.c.verdict_counts_frozen_at).where(arena_problem_sets.c.id == set_id)
        )
        is None
    )


@pytest.mark.asyncio
async def test_backfill_reports_rejudgment_disagreement(session: AsyncSession) -> None:
    set_id, student_id, problem_id = await _legacy_set(session, (Verdict.WA,))
    submission_id = await session.scalar(
        select(arena_submissions.c.id).where(arena_submissions.c.problem_set_id == set_id)
    )
    assert submission_id is not None
    await _rejudge(session, submission_id, Verdict.AC)
    await session.commit()

    result = await backfill.backfill_verdict_counts(session, set_id=set_id)
    assert "disagrees" in result.skipped[0].reason
    assert student_id in result.skipped[0].reason
    assert problem_id in result.skipped[0].reason
    assert await _counts(session, set_id) == {}


@pytest.mark.asyncio
async def test_backfill_counts_only_active_judgments(session: AsyncSession) -> None:
    """A superseded WA and its replacement AC are one submission in the backfill."""
    set_id, _student_id, _problem_id = await _legacy_set(session, (Verdict.WA,), rejudge_to=Verdict.AC)

    result = await backfill.backfill_verdict_counts(session, set_id=set_id)
    assert len(result.rebuilt) == 1
    assert await _counts(session, set_id) == {"AC": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("verdicts", [(), (None,)])
async def test_backfill_marks_recoverable_zero_counts(
    session: AsyncSession, verdicts: tuple[Verdict | None, ...]
) -> None:
    set_id, _student_id, _problem_id = await _legacy_set(session, verdicts)
    result = await backfill.backfill_verdict_counts(session, set_id=set_id)
    assert result.rebuilt[0].rows == 0
    assert await _counts(session, set_id) == {}
    assert (
        await session.scalar(
            select(arena_problem_sets.c.verdict_counts_frozen_at).where(arena_problem_sets.c.id == set_id)
        )
        is not None
    )


@pytest.mark.asyncio
async def test_backfill_locks_before_selecting_candidates(session: AsyncSession) -> None:
    """Eligibility must be read after lifecycle serialization, including in dry runs."""
    set_id, _student_id, _problem_id = await _legacy_set(session, ())

    async def close_lock_race(locked_session: AsyncSession) -> None:
        # Simulate another backfill completing while this caller waits for the lock.
        await locked_session.execute(
            arena_problem_sets.update().where(arena_problem_sets.c.id == set_id).values(verdict_counts_frozen_at=NOW)
        )

    with patch.object(backfill, "lock_arena_derived_data", AsyncMock(side_effect=close_lock_race)) as lock:
        result = await backfill.backfill_verdict_counts(session, set_id=set_id, dry_run=True)
    lock.assert_awaited_once_with(session)
    assert result.outcomes == ()
