#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Frozen distributions and historical availability in class reports."""

from __future__ import annotations

from datetime import timedelta

import pytest
from arena_verdict_report_helpers import (
    _build,
    _counts,
    _drop_counts_marker,
    _drop_membership_history,
    _frozen_set,
    _make_set,
    _rejudge,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_arena_problem_set_service import (
    NOW,
    _enroll,
    _make_class,
    _make_language,
    _make_problem,
    _make_user,
    _submit,
)

from arena.models.arena_submissions import ArenaSubmissionJudgment
from shared.db_schema.arena import (
    arena_problem_set_result_snapshots,
    arena_problem_set_verdict_count_snapshots,
)
from shared.enumerations import ArenaRole, Verdict
from shared.services.arena_problem_set_snapshots import snapshot_problem_set
from shared.services.arena_problem_set_verdict_counts import best_verdict_from_counts


@pytest.mark.asyncio
async def test_frozen_set_reads_the_counts_frozen_with_it(session: AsyncSession) -> None:
    """Neither a later rejudge nor a later attempt moves a frozen number."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    deadline = NOW - timedelta(days=1)
    set_id = await _make_set(session, teacher, arena_class, name="Lista", deadline=deadline, problems=[problem])
    submission = await _submit(
        session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.WA
    )
    await snapshot_problem_set(session, set_id=set_id, now=deadline)

    before = await _build(session, teacher, arena_class)
    assert _counts(before) == [{"judged": 1, Verdict.WA.value: 1}]

    # The judge rejudges the attempt to accepted and the student tries again; the
    # frozen counts describe the closure, not the set's state today.
    await _rejudge(session, submission.id, Verdict.AC)
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.RE)

    after = await _build(session, teacher, arena_class)

    assert _counts(after) == [{"judged": 1, Verdict.WA.value: 1}]


@pytest.mark.asyncio
async def test_frozen_counts_reproduce_the_frozen_best_verdict(session: AsyncSession) -> None:
    """The best verdict derivable from the counts is the one the snapshot froze."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    other = await _make_problem(session, teacher)
    deadline = NOW - timedelta(days=1)
    set_id = await _make_set(session, teacher, arena_class, name="Lista", deadline=deadline, problems=[problem, other])
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.WA)
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.AC)
    await _submit(session, user=student, problem=other, language=language, set_id=set_id, verdict=Verdict.TLE)
    await snapshot_problem_set(session, set_id=set_id, now=deadline)

    count_rows = (
        await session.execute(
            select(
                arena_problem_set_verdict_count_snapshots.c.snapshot_problem_key,
                arena_problem_set_verdict_count_snapshots.c.final_verdict,
                arena_problem_set_verdict_count_snapshots.c.submission_count,
            ).where(arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_id)
        )
    ).all()
    result_rows = (
        await session.execute(
            select(
                arena_problem_set_result_snapshots.c.snapshot_problem_key,
                arena_problem_set_result_snapshots.c.best_verdict,
            ).where(arena_problem_set_result_snapshots.c.problem_set_id == set_id)
        )
    ).all()
    grouped: dict[str, dict[str, int]] = {}
    for row in count_rows:
        grouped.setdefault(row.snapshot_problem_key, {})[row.final_verdict] = row.submission_count

    assert {row.snapshot_problem_key: row.best_verdict for row in result_rows} == {
        problem.id: Verdict.AC.value,
        other.id: Verdict.TLE.value,
    }
    assert grouped == {
        problem.id: {Verdict.WA.value: 1, Verdict.AC.value: 1},
        other.id: {Verdict.TLE.value: 1},
    }
    for row in result_rows:
        assert best_verdict_from_counts(grouped.get(row.snapshot_problem_key, {})) == row.best_verdict


@pytest.mark.asyncio
async def test_frozen_set_without_membership_history_counts_live(session: AsyncSession) -> None:
    """A set frozen before membership history is read live, exactly like its AC."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    deadline = NOW - timedelta(days=1)
    set_id = await _make_set(session, teacher, arena_class, name="Lista", deadline=deadline, problems=[problem])
    await _drop_membership_history(session, set_id, deadline=deadline)
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.WA)

    report = await _build(session, teacher, arena_class)

    assert _counts(report) == [{"judged": 1, Verdict.WA.value: 1}]


@pytest.mark.asyncio
async def test_frozen_set_without_counts_has_no_cells_at_all(session: AsyncSession) -> None:
    """A set whose counts could not be rebuilt is empty, not approximated."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    deadline = NOW - timedelta(days=1)
    set_id = await _frozen_set(session, teacher, arena_class, name="Lista", deadline=deadline, problems=[problem])
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.WA)
    await _drop_counts_marker(session, set_id)

    report = await _build(session, teacher, arena_class)

    row = report.students[0]
    assert row.verdicts.cells[0] is None
    assert row.verdicts.total is None
    assert report.verdict_set_averages[0] is None
    assert report.verdict_total_average is None


@pytest.mark.asyncio
async def test_pending_at_closure_stays_out_of_frozen_counts_after_judgment(session: AsyncSession) -> None:
    """Finishing a pending attempt cannot enlarge a frozen denominator or its AC count."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    language = await _make_language(session)
    set_id = await _make_set(
        session, teacher, arena_class, name="Pending at closure", deadline=NOW - timedelta(days=1), problems=[problem]
    )
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.WA)
    pending = await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=None)
    await snapshot_problem_set(session, set_id=set_id, now=NOW)
    judgment = await session.scalar(
        select(ArenaSubmissionJudgment).where(ArenaSubmissionJudgment.submission_id == pending.id)
    )
    assert judgment is not None
    judgment.final_verdict = Verdict.AC.value
    await session.flush()

    report = await _build(session, teacher, arena_class)
    assert _counts(report) == [{"judged": 1, Verdict.WA.value: 1}]
    assert report.students[0].cells[0].ac_count == 0
