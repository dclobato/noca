#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the per-verdict submission statistics of the class report."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from arena_verdict_report_helpers import (
    _as_counts,
    _build,
    _counts,
    _make_set,
    _rejudge,
    _row_of,
)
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

from arena.services import arena_class_full_report_service as full
from arena.services import arena_problem_set_service as svc
from arena.services.arena_class_verdict_report_service import VERDICT_COLUMNS
from shared.enumerations import ArenaRole, Verdict


@pytest.mark.asyncio
async def test_every_judged_submission_is_counted_by_its_verdict(session: AsyncSession) -> None:
    """Two accepted, one wrong answer and one time limit: four judged submissions."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    first = await _make_problem(session, teacher)
    second = await _make_problem(session, teacher)
    set_id = await _make_set(
        session, teacher, arena_class, name="Lista", deadline=NOW - timedelta(days=1), problems=[first, second]
    )
    for verdict in (Verdict.AC, Verdict.AC, Verdict.WA):
        await _submit(session, user=student, problem=first, language=language, set_id=set_id, verdict=verdict)
    await _submit(session, user=student, problem=second, language=language, set_id=set_id, verdict=Verdict.TLE)

    report = await _build(session, teacher, arena_class)

    assert _counts(report) == [{"judged": 4, Verdict.AC.value: 2, Verdict.WA.value: 1, Verdict.TLE.value: 1}]
    cell = report.students[0].verdicts.cells[0]
    assert cell is not None
    assert cell.rates[VERDICT_COLUMNS.index(Verdict.WA)] == 25.0
    assert cell.rates[VERDICT_COLUMNS.index(Verdict.TLE)] == 25.0


@pytest.mark.asyncio
async def test_pending_submissions_leave_both_the_counts_and_the_denominator(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    set_id = await _make_set(
        session, teacher, arena_class, name="Lista", deadline=NOW - timedelta(days=1), problems=[problem]
    )
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.WA)
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=None)

    report = await _build(session, teacher, arena_class)

    assert _counts(report) == [{"judged": 1, Verdict.WA.value: 1}]
    cell = report.students[0].verdicts.cells[0]
    assert cell is not None
    assert cell.rates[VERDICT_COLUMNS.index(Verdict.WA)] == 100.0


@pytest.mark.asyncio
async def test_rejudged_attempt_keeps_only_its_current_verdict(session: AsyncSession) -> None:
    """A rejudged submission is one attempt, with the verdict it carries now."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    set_id = await _make_set(
        session, teacher, arena_class, name="Lista", deadline=NOW - timedelta(days=1), problems=[problem]
    )
    await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.AC)
    wrong = await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.WA)
    await _rejudge(session, wrong.id, Verdict.AC)

    report = await _build(session, teacher, arena_class)

    assert _counts(report) == [{"judged": 2, Verdict.AC.value: 2}]


@pytest.mark.asyncio
async def test_private_submissions_are_not_counted(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    await _make_set(session, teacher, arena_class, name="Lista", deadline=NOW - timedelta(days=1), problems=[problem])
    await _submit(session, user=student, problem=problem, language=language, set_id=None, verdict=Verdict.AC)

    report = await _build(session, teacher, arena_class)

    assert _counts(report) == [{"judged": 0}]


@pytest.mark.asyncio
async def test_slice_without_submissions_is_zero_with_empty_percentages(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    await _make_set(session, teacher, arena_class, name="Lista", deadline=NOW - timedelta(days=1), problems=[problem])

    report = await _build(session, teacher, arena_class)

    assert _counts(report) == [{"judged": 0}]
    average = report.verdict_set_averages[0]
    assert average is not None
    assert average.judged == 0.0
    assert average.counts == (0.0,) * len(VERDICT_COLUMNS)
    assert average.rates == (None,) * len(VERDICT_COLUMNS)


@pytest.mark.asyncio
async def test_student_total_sums_the_lists_and_divides_by_the_summed_judged(session: AsyncSession) -> None:
    """Percentages of a total come from summed counts, never from averaged ones."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    first = await _make_problem(session, teacher)
    second = await _make_problem(session, teacher)
    newest = await _make_set(
        session, teacher, arena_class, name="Novas", deadline=NOW - timedelta(days=1), problems=[first]
    )
    oldest = await _make_set(
        session, teacher, arena_class, name="Antigas", deadline=NOW - timedelta(days=10), problems=[second]
    )
    await _submit(session, user=student, problem=first, language=language, set_id=newest, verdict=Verdict.WA)
    await _submit(session, user=student, problem=first, language=language, set_id=newest, verdict=Verdict.TLE)
    await _submit(session, user=student, problem=second, language=language, set_id=oldest, verdict=Verdict.RE)
    await _submit(session, user=student, problem=second, language=language, set_id=oldest, verdict=Verdict.RE)

    report = await _build(session, teacher, arena_class)

    assert _counts(report)[0] == {"judged": 2, Verdict.WA.value: 1, Verdict.TLE.value: 1}
    assert _counts(report)[1] == {"judged": 2, Verdict.RE.value: 2}
    total = report.students[0].verdicts.total
    assert _as_counts(total) == {"judged": 4, Verdict.WA.value: 1, Verdict.TLE.value: 1, Verdict.RE.value: 2}
    assert total is not None
    assert total.rates[VERDICT_COLUMNS.index(Verdict.RE)] == 50.0
    assert report.verdict_total_average is not None
    assert report.verdict_total_average.judged == 4.0
    assert report.verdict_total_average.rates[VERDICT_COLUMNS.index(Verdict.RE)] == 50.0


@pytest.mark.asyncio
async def test_class_average_means_the_counts_and_aggregates_the_rates(session: AsyncSession) -> None:
    """One student with ten judged submissions and one with two: 3.5 of 6.0 is 58.3."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    heavy = await _make_user(session)
    light = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, heavy)
    await _enroll(session, arena_class, light)
    problems = [await _make_problem(session, teacher) for _ in range(5)]
    set_id = await _make_set(
        session, teacher, arena_class, name="Lista", deadline=NOW - timedelta(days=1), problems=problems
    )
    for problem in problems:
        for verdict in (Verdict.WA, Verdict.AC):
            await _submit(session, user=heavy, problem=problem, language=language, set_id=set_id, verdict=verdict)
    for _ in range(2):
        await _submit(session, user=light, problem=problems[0], language=language, set_id=set_id, verdict=Verdict.WA)

    report = await _build(session, teacher, arena_class)

    average = report.verdict_set_averages[0]
    assert average is not None
    assert average.judged == 6.0
    wa_position = VERDICT_COLUMNS.index(Verdict.WA)
    assert average.counts[wa_position] == 3.5
    assert average.rates[wa_position] == pytest.approx(100 * 7 / 12)
    total_average = report.verdict_total_average
    assert total_average is not None
    assert total_average.judged == 6.0
    assert total_average.counts[wa_position] == 3.5
    assert total_average.rates[wa_position] == pytest.approx(100 * 7 / 12)


@pytest.mark.asyncio
async def test_class_average_divisor_includes_students_without_submissions(session: AsyncSession) -> None:
    """A student who never submitted still divides the class means."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    solver = await _make_user(session)
    idler = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, solver)
    await _enroll(session, arena_class, idler)
    problem = await _make_problem(session, teacher)
    set_id = await _make_set(
        session, teacher, arena_class, name="Lista", deadline=NOW - timedelta(days=1), problems=[problem]
    )
    for verdict in (Verdict.WA, Verdict.WA, Verdict.WA, Verdict.WA):
        await _submit(session, user=solver, problem=problem, language=language, set_id=set_id, verdict=verdict)

    report = await _build(session, teacher, arena_class)

    assert _as_counts(_row_of(report, solver.id).verdicts.total) == {"judged": 4, Verdict.WA.value: 4}
    assert _as_counts(_row_of(report, idler.id).verdicts.total) == {"judged": 0}
    average = report.verdict_set_averages[0]
    assert average is not None
    assert average.judged == 2.0
    assert average.counts[VERDICT_COLUMNS.index(Verdict.WA)] == 2.0


@pytest.mark.asyncio
async def test_class_without_students_has_no_average(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    arena_class = await _make_class(session, teacher)
    problem = await _make_problem(session, teacher)
    await _make_set(session, teacher, arena_class, name="Lista", deadline=NOW - timedelta(days=1), problems=[problem])

    report = await _build(session, teacher, arena_class)

    # Nobody is there to average, so neither the set block nor the total block
    # carries a value.
    assert report.students == ()
    assert report.verdict_set_averages[0] is None
    assert report.verdict_total_average is None


@pytest.mark.asyncio
async def test_class_without_closed_sets_reports_nothing(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)

    report = await _build(session, teacher, arena_class)

    assert report.sets == ()
    assert report.verdict_set_averages == ()
    assert report.verdict_total_average is None
    assert report.students[0].verdicts.cells == ()
    assert report.students[0].verdicts.total is None


@pytest.mark.asyncio
async def test_missing_class_raises_not_found(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    with pytest.raises(svc.ArenaProblemSetNotFoundError):
        await full.build_class_full_report(
            session,
            actor_id=teacher.id,
            actor_role=teacher.role,
            class_id=str(uuid.uuid4()),
            now=NOW,
        )
