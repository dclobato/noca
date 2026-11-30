#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for retirement and exceptional Arena problem purge invariants."""

import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_submissions import ArenaSubmissionJudgment
from arena.services import admin_problem_lifecycle_service as lifecycle
from arena.services import arena_class_full_report_service as class_reports
from arena.services import arena_problem_set_management_service as set_management
from arena.services import arena_problem_set_snapshot_service as snapshots
from arena.services import arena_student_problem_set_service as student_sets
from arena.services.pagination_service import PaginationParams
from arena.services.problem_access_service import can_view_problem
from shared.db_schema.arena import (
    arena_ai_batch_jobs,
    arena_problem_custom_validators,
    arena_problem_set_membership_snapshots,
    arena_problem_set_problems,
    arena_problem_set_result_snapshots,
    arena_problem_set_verdict_count_snapshots,
    arena_submissions,
)
from shared.enumerations import (
    ArenaAIBatchJobStatus,
    ArenaRole,
    CustomValidatorCandidateState,
    Verdict,
)
from shared.services.testcase_files import get_problem_testcase_dir
from tests.arena.test_arena_problem_set_service import (
    NOW,
    _accepting_set,
    _enroll,
    _make_class,
    _make_language,
    _make_problem,
    _make_user,
    _submit,
)


@pytest.mark.asyncio
async def test_retire_disables_problem_and_preserves_assignment_access(session: AsyncSession) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    outsider = await _make_user(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    await _accepting_set(session, teacher, arena_class, problems=[problem])
    previous_generation = problem.public_export_generation

    impact = await lifecycle.retire_problem(session, problem.id, now=NOW)
    await session.refresh(problem)

    assert impact.retired_at == NOW
    assert problem.enabled is False
    assert problem.public_export_generation == previous_generation + 1
    assert await can_view_problem(
        session,
        problem,
        viewer_id=student.id,
        viewer_role=student.role,
        viewer_can_edit=student.can_edit,
    )
    assert not await can_view_problem(
        session,
        problem,
        viewer_id=outsider.id,
        viewer_role=outsider.role,
        viewer_can_edit=outsider.can_edit,
    )

    await lifecycle.unretire_problem(session, problem.id)
    assert problem.retired_at is None
    assert problem.enabled is False


@pytest.mark.asyncio
async def test_normal_delete_refuses_any_submission(session: AsyncSession, tmp_path: Path) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    problem = await _make_problem(session, owner)
    problem.enabled = False
    await _submit(
        session,
        user=student,
        problem=problem,
        language=language,
        set_id=None,
        verdict=Verdict.WA,
    )

    blockers = await lifecycle.inspect_problem_draft_deletion_blockers(session, problem.id)

    with pytest.raises(lifecycle.ProblemLifecycleConflictError, match="has 1 submission"):
        await lifecycle.prepare_draft_deletion(session, problem.id, testcase_dir=tmp_path)

    assert blockers.submission_count == 1
    assert blockers.sets == ()
    assert await session.get(ArenaProblem, problem.id) is problem


@pytest.mark.asyncio
async def test_purge_refuses_nonterminal_judgment(session: AsyncSession, tmp_path: Path) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    problem = await _make_problem(session, owner)
    submission = await _submit(
        session,
        user=student,
        problem=problem,
        language=language,
        set_id=None,
        verdict=None,
    )
    judgment = await session.scalar(
        select(ArenaSubmissionJudgment).where(ArenaSubmissionJudgment.submission_id == submission.id)
    )
    assert judgment is not None
    judgment.status = "JUDGING"
    await session.flush()
    preview = await lifecycle.inspect_problem_impact(session, problem.id)

    with pytest.raises(lifecycle.ProblemLifecycleConflictError, match="Wait for judging"):
        await lifecycle.prepare_admin_purge(
            session,
            problem.id,
            testcase_dir=tmp_path,
            expected_confirmation_token=preview.confirmation_token,
        )

    assert await session.get(ArenaProblem, problem.id) is problem


@pytest.mark.asyncio
async def test_purge_detaches_closed_history_and_deletes_live_records(
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher, rating=75, title="Frozen title")
    set_id = await _accepting_set(session, teacher, arena_class, problems=[problem])
    submission = await _submit(
        session,
        user=student,
        problem=problem,
        language=language,
        set_id=set_id,
        verdict=Verdict.AC,
    )
    await snapshots.snapshot_problem_set(session, set_id=set_id, now=NOW + timedelta(days=2))
    preview = await lifecycle.inspect_problem_impact(session, problem.id)

    prepared = await lifecycle.prepare_admin_purge(
        session,
        problem.id,
        testcase_dir=tmp_path,
        expected_confirmation_token=preview.confirmation_token,
    )

    assert await session.get(ArenaProblem, problem.id) is None
    assert await session.scalar(select(arena_submissions.c.id).where(arena_submissions.c.id == submission.id)) is None
    membership = (
        (
            await session.execute(
                select(arena_problem_set_membership_snapshots).where(
                    arena_problem_set_membership_snapshots.c.problem_set_id == set_id
                )
            )
        )
        .mappings()
        .one()
    )
    assert membership["problem_id"] is None
    assert membership["title"] == "Frozen title"
    result = (
        (
            await session.execute(
                select(arena_problem_set_result_snapshots).where(
                    arena_problem_set_result_snapshots.c.problem_set_id == set_id,
                    arena_problem_set_result_snapshots.c.user_id == student.id,
                )
            )
        )
        .mappings()
        .one()
    )
    assert result["best_verdict"] == Verdict.AC.value
    assert result["rating"] == 75
    verdict_counts = (
        await session.execute(
            select(
                arena_problem_set_verdict_count_snapshots.c.final_verdict,
                arena_problem_set_verdict_count_snapshots.c.submission_count,
            ).where(arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_id)
        )
    ).all()
    assert [(row.final_verdict, row.submission_count) for row in verdict_counts] == [(Verdict.AC.value, 1)]
    frozen_ratings = await snapshots.list_snapshot_ratings(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=set_id,
    )
    assert [(row.problem_id, row.rating) for row in frozen_ratings] == [(problem.id, 75)]
    detail = await student_sets.get_student_problem_set_detail(
        session,
        actor_id=student.id,
        actor_role=student.role,
        set_id=set_id,
        now=NOW + timedelta(days=2),
    )
    assert detail.problems[0].purged is True
    assert detail.problems[0].title == "Frozen title (purged)"
    assert detail.user_snapshot_rating == 75
    managed_problems = await set_management.list_problem_set_problems(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=set_id,
    )
    assert [(row.arena_number, row.title, row.purged) for row in managed_problems] == [
        (problem.arena_number, "Frozen title", True)
    ]
    teacher_report = await set_management.build_teacher_problem_set_report(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=set_id,
        now=NOW + timedelta(days=2),
    )
    assert [(row.problem_id, row.arena_number) for row in teacher_report.problems] == [
        (problem.id, problem.arena_number)
    ]
    assert teacher_report.students[0].verdicts == (Verdict.AC.value,)
    student_list = await student_sets.list_student_problem_sets_paginated(
        session,
        actor_id=student.id,
        actor_role=student.role,
        class_id=arena_class.id,
        now=NOW + timedelta(days=2),
        params=PaginationParams(page=1, per_page=25),
    )
    assert student_list.items[0].problem_count == 1
    assert student_list.items[0].user_ac_count == 1
    class_report = await class_reports.build_class_full_report(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=arena_class.id,
        now=NOW + timedelta(days=2),
    )
    assert class_report.sets[0].problem_count == 1
    assert class_report.students[0].cells[0].ac_count == 1
    prepared.quarantine.discard()


def _seed_testcase_files(problem_id: str, testcase_dir: Path) -> Path:
    """Write one problem's test-case directory the way an editor save would."""
    directory = get_problem_testcase_dir(problem_id, testcase_dir)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "001.in").write_text("1 2\n")
    (directory / "001.out").write_text("3\n")
    return directory


@pytest.mark.asyncio
async def test_normal_delete_refuses_an_enabled_problem(session: AsyncSession, tmp_path: Path) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    problem = await _make_problem(session, owner)

    with pytest.raises(lifecycle.ProblemLifecycleConflictError, match="disabled draft"):
        await lifecycle.prepare_draft_deletion(session, problem.id, testcase_dir=tmp_path)

    assert await session.get(ArenaProblem, problem.id) is problem


@pytest.mark.asyncio
async def test_normal_delete_refuses_a_retired_problem(session: AsyncSession, tmp_path: Path) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    problem = await _make_problem(session, owner)
    await lifecycle.retire_problem(session, problem.id, now=NOW)

    with pytest.raises(lifecycle.ProblemLifecycleConflictError, match="disabled draft"):
        await lifecycle.prepare_draft_deletion(session, problem.id, testcase_dir=tmp_path)

    assert await session.get(ArenaProblem, problem.id) is problem


@pytest.mark.asyncio
async def test_normal_delete_refuses_a_problem_assigned_to_another_teachers_set(
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """The author owns the problem, not the assignment another teacher built on it."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    other_teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    arena_class = await _make_class(session, other_teacher)
    problem = await _make_problem(session, owner)
    set_id = await _accepting_set(session, other_teacher, arena_class, problems=[problem])
    problem.enabled = False
    await session.flush()

    blockers = await lifecycle.inspect_problem_draft_deletion_blockers(session, problem.id)

    with pytest.raises(lifecycle.ProblemLifecycleConflictError, match="assigned to 1 problem set"):
        await lifecycle.prepare_draft_deletion(session, problem.id, testcase_dir=tmp_path)

    assert blockers.submission_count == 0
    assert [item.set_id for item in blockers.sets] == [set_id]
    assert await session.get(ArenaProblem, problem.id) is problem
    assert (
        await session.scalar(
            select(arena_problem_set_problems.c.problem_id).where(
                arena_problem_set_problems.c.problem_set_id == set_id,
            )
        )
        == problem.id
    )


@pytest.mark.asyncio
async def test_normal_delete_reports_submissions_and_assignments_together(
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    problem = await _make_problem(session, owner)
    set_id = await _accepting_set(session, teacher, arena_class, problems=[problem])
    await _submit(
        session,
        user=student,
        problem=problem,
        language=language,
        set_id=set_id,
        verdict=Verdict.WA,
    )
    problem.enabled = False
    await session.flush()

    blockers = await lifecycle.inspect_problem_draft_deletion_blockers(session, problem.id)

    with pytest.raises(
        lifecycle.ProblemLifecycleConflictError,
        match="has 1 submission and is assigned to 1 problem set",
    ):
        await lifecycle.prepare_draft_deletion(session, problem.id, testcase_dir=tmp_path)

    assert blockers.submission_count == 1
    assert [item.set_id for item in blockers.sets] == [set_id]


@pytest.mark.asyncio
async def test_draft_deletion_discards_testcase_files_after_commit(
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    problem = await _make_problem(session, owner)
    problem.enabled = False
    await session.flush()
    directory = _seed_testcase_files(problem.id, tmp_path)

    prepared = await lifecycle.prepare_draft_deletion(session, problem.id, testcase_dir=tmp_path)
    assert not directory.exists(), "files are quarantined before the database delete"

    prepared.quarantine.discard()

    assert await session.get(ArenaProblem, problem.id) is None
    assert not directory.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_draft_deletion_restores_testcase_files_when_the_delete_fails(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after the move must put the artifacts back, not strand them."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    problem = await _make_problem(session, owner)
    problem.enabled = False
    await session.flush()
    directory = _seed_testcase_files(problem.id, tmp_path)

    async def _explode(_instance: object) -> None:
        raise RuntimeError("database delete failed")

    monkeypatch.setattr(session, "delete", _explode)

    with pytest.raises(RuntimeError, match="database delete failed"):
        await lifecycle.prepare_draft_deletion(session, problem.id, testcase_dir=tmp_path)

    assert (directory / "001.in").read_text() == "1 2\n"
    assert (directory / "001.out").read_text() == "3\n"
    assert [path for path in tmp_path.iterdir()] == [directory], "no quarantine directory is left behind"


@pytest.mark.asyncio
async def test_purge_refuses_a_stale_confirmation_token(session: AsyncSession, tmp_path: Path) -> None:
    """The typed confirmation is bound to the inventory the admin reviewed."""
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    await _accepting_set(session, teacher, arena_class, problems=[problem])
    reviewed = await lifecycle.inspect_problem_impact(session, problem.id)

    # A student submits between the preview and the confirmation.
    await _submit(session, user=student, problem=problem, language=language, set_id=None, verdict=Verdict.WA)

    with pytest.raises(lifecycle.ProblemLifecycleConflictError, match="impact changed"):
        await lifecycle.prepare_admin_purge(
            session,
            problem.id,
            testcase_dir=tmp_path,
            expected_confirmation_token=reviewed.confirmation_token,
        )

    assert await session.get(ArenaProblem, problem.id) is problem

    refreshed = await lifecycle.inspect_problem_impact(session, problem.id)
    assert refreshed.confirmation_token != reviewed.confirmation_token
    prepared = await lifecycle.prepare_admin_purge(
        session,
        problem.id,
        testcase_dir=tmp_path,
        expected_confirmation_token=refreshed.confirmation_token,
    )
    assert await session.get(ArenaProblem, problem.id) is None
    prepared.quarantine.discard()


@pytest.mark.asyncio
async def test_purge_refuses_a_nonterminal_ai_batch_job(session: AsyncSession, tmp_path: Path) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    student = await _make_user(session)
    language = await _make_language(session)
    problem = await _make_problem(session, owner)
    submission = await _submit(
        session,
        user=student,
        problem=problem,
        language=language,
        set_id=None,
        verdict=Verdict.AC,
    )
    await session.execute(
        arena_ai_batch_jobs.insert().values(
            id=str(uuid.uuid4()),
            submission_id=submission.id,
            local_status=ArenaAIBatchJobStatus.SUBMITTED.value,
        )
    )
    await session.flush()
    preview = await lifecycle.inspect_problem_impact(session, problem.id)
    assert preview.nonterminal_ai_job_count == 1

    with pytest.raises(lifecycle.ProblemLifecycleConflictError, match="AI review"):
        await lifecycle.prepare_admin_purge(
            session,
            problem.id,
            testcase_dir=tmp_path,
            expected_confirmation_token=preview.confirmation_token,
        )

    assert await session.get(ArenaProblem, problem.id) is problem


@pytest.mark.asyncio
async def test_purge_refuses_a_pending_custom_validator(session: AsyncSession, tmp_path: Path) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    language = await _make_language(session)
    problem = await _make_problem(session, owner)
    await session.execute(
        arena_problem_custom_validators.insert().values(
            validator_type=problem.validator_type,
            problem_id=problem.id,
            candidate_language_id=language.id,
            candidate_source="int main(){}",
            candidate_token=str(uuid.uuid4()),
            candidate_state=CustomValidatorCandidateState.PENDING,
        )
    )
    await session.flush()
    preview = await lifecycle.inspect_problem_impact(session, problem.id)
    assert preview.validation_pending is True

    with pytest.raises(lifecycle.ProblemLifecycleConflictError, match="validation"):
        await lifecycle.prepare_admin_purge(
            session,
            problem.id,
            testcase_dir=tmp_path,
            expected_confirmation_token=preview.confirmation_token,
        )

    assert await session.get(ArenaProblem, problem.id) is problem


@pytest.mark.asyncio
async def test_purge_allows_a_finished_invalid_custom_validator(session: AsyncSession, tmp_path: Path) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    language = await _make_language(session)
    problem = await _make_problem(session, owner)
    await session.execute(
        arena_problem_custom_validators.insert().values(
            validator_type=problem.validator_type,
            problem_id=problem.id,
            candidate_language_id=language.id,
            candidate_source="int main(){}",
            candidate_token=str(uuid.uuid4()),
            candidate_state=CustomValidatorCandidateState.INVALID,
            candidate_compile_log="compilation failed",
            candidate_validated_at=NOW,
        )
    )
    await session.flush()

    preview = await lifecycle.inspect_problem_impact(session, problem.id)

    assert preview.validation_pending is False
    await lifecycle.prepare_admin_purge(
        session,
        problem.id,
        testcase_dir=tmp_path,
        expected_confirmation_token=preview.confirmation_token,
    )
    assert await session.get(ArenaProblem, problem.id) is None


@pytest.mark.asyncio
async def test_purge_accepts_a_migrated_frozen_set_without_a_deadline(
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    arena_class = await _make_class(session, teacher)
    problem = await _make_problem(session, teacher)
    set_id = await _accepting_set(session, teacher, arena_class, problems=[problem])
    problem_set = await session.get(ArenaProblemSet, set_id)
    assert problem_set is not None
    problem_set.deadline = None
    problem_set.membership_frozen_at = NOW
    await session.execute(
        arena_problem_set_membership_snapshots.insert().values(
            problem_set_id=set_id,
            snapshot_problem_key=problem.id,
            problem_id=problem.id,
            arena_number=problem.arena_number,
            title=problem.title,
            snapshot_at=NOW,
        )
    )
    await session.flush()

    preview = await lifecycle.inspect_problem_impact(session, problem.id)
    prepared = await lifecycle.prepare_admin_purge(
        session,
        problem.id,
        testcase_dir=tmp_path,
        expected_confirmation_token=preview.confirmation_token,
    )

    assert prepared.impact.problem_id == problem.id
    assert await session.get(ArenaProblem, problem.id) is None


@pytest.mark.asyncio
async def test_purge_restores_testcase_files_when_the_delete_fails(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    problem = await _make_problem(session, owner)
    directory = _seed_testcase_files(problem.id, tmp_path)
    preview = await lifecycle.inspect_problem_impact(session, problem.id)

    async def _explode(_instance: object) -> None:
        raise RuntimeError("database delete failed")

    monkeypatch.setattr(session, "delete", _explode)

    with pytest.raises(RuntimeError, match="database delete failed"):
        await lifecycle.prepare_admin_purge(
            session,
            problem.id,
            testcase_dir=tmp_path,
            expected_confirmation_token=preview.confirmation_token,
        )

    assert (directory / "001.in").read_text() == "1 2\n"
    assert [path for path in tmp_path.iterdir()] == [directory]
