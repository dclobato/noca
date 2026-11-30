#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Verify the first-solve queue through each final-verdict writer."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind
from shared.db_schema import submission_judgments, submissions
from shared.enumerations import JudgmentStatus, TaskType, Verdict
from tests.web.test_contest_admin_problem_checker import _seed_language
from tests.web.test_judging_data_fix import _member, _team
from web.models import Contest, ContestEvent, Problem, SubmissionJudgment, User
from web.models.contest import Task
from web.models.problem import ProblemLimitChangeBatch, ProblemLimitChangeBatchSubmission
from web.services.contest_event_service.report import summarize
from web.services.judging_service import override_verdict, rejudge_submission
from web.services.judging_service.failure_recovery_confirm import confirm_recovery_batch
from web.services.judging_service.failure_recovery_prepare import prepare_recovery_batch
from web.services.judging_service.failure_selection import FailureFilters
from web.services.judging_service.rejudge import create_balloon_task_if_needed
from web.services.judging_service.rejudge_batch import queue_limit_change_batch_rejudges
from web.services.judging_service.rejudge_settlement import settle_ordinary_rejudges
from web.services.task_reaper import conclude_finished_contest_tasks
from web.services.task_service import create_balloon_task

_REASON = "Checked the judgment results again."


async def _judge(
    session: AsyncSession, problem: Problem, team: User, seconds: int, verdict: Verdict | None
) -> SubmissionJudgment:
    """Create a submission at a fixed contest time with its initial verdict."""
    status = JudgmentStatus.FAILED if verdict is None else JudgmentStatus.DONE
    judgment = await _member(session, problem, team, status)
    await session.execute(
        submissions.update().where(submissions.c.id == judgment.submission_id).values(timestamp_seconds=seconds)
    )
    await session.execute(
        submission_judgments.update()
        .where(submission_judgments.c.id == judgment.id)
        .values(autojudge_verdict=verdict, final_verdict=verdict)
    )
    return judgment


async def _current_tasks(session: AsyncSession, problem: Problem) -> list[Task]:
    """Read the live staff queue, including task history for completed deliveries."""
    return list(
        await session.scalars(
            select(Task)
            .where(Task.problem_id == problem.id, Task.balloon_revoked.is_(False))
            .execution_options(populate_existing=True)
        )
    )


@pytest.mark.parametrize(
    ("origin", "cause_kind"),
    [
        ("individual", ContestEventKind.REJUDGE),
        ("limit", ContestEventKind.REJUDGE_LIMIT_BATCH),
        ("recovery", ContestEventKind.REJUDGE_RECOVERY_BATCH),
        ("override", ContestEventKind.VERDICT_OVERRIDE),
    ],
)
async def test_each_verdict_change_can_transfer_the_star(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    admin_user: User,
    origin: str,
    cause_kind: ContestEventKind,
) -> None:
    """Every request origin produces the same typed task changes after finality."""
    await _seed_language(session)
    first = await _team(session, running_contest, "first")
    earlier = await _team(session, running_contest, "earlier")
    await _judge(session, contest_problem, first, 120, Verdict.AC)
    before = None if origin == "recovery" else Verdict.TLE
    old = await _judge(session, contest_problem, earlier, 60, before)
    star = await create_balloon_task(
        session,
        contest=running_contest,
        problem_id=contest_problem.id,
        team_id=first.id,
        task_type=TaskType.FIRST_BALLOON,
    )
    star.acquired_at = star.finished_at = datetime.now(UTC)
    await session.commit()

    if origin == "override":
        await override_verdict(session, old.submission_id, Verdict.AC, _REASON, admin_user, running_contest)
    else:
        if origin == "individual":
            await rejudge_submission(
                session, old.submission_id, admin_user, running_contest, reason=_REASON, expected_judgment_id=old.id
            )
        elif origin == "limit":
            batch = ProblemLimitChangeBatch(
                contest_id=running_contest.id, problem_id=contest_problem.id, triggered_by_user_id=admin_user.id
            )
            session.add(batch)
            await session.flush()
            session.add(
                ProblemLimitChangeBatchSubmission(
                    batch_id=batch.id,
                    submission_id=old.submission_id,
                    language_id=old.submission.language_id,
                    original_judgment_id=old.id,
                    original_final_verdict=before,
                )
            )
            await session.flush()
            await queue_limit_change_batch_rejudges(session, batch, running_contest, admin_user, None)
        else:
            batch = await prepare_recovery_batch(
                session, running_contest, admin_user, filters=FailureFilters(), submission_ids=[old.submission_id]
            )
            await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=_REASON)
        replacement = submission_judgments.update().where(
            submission_judgments.c.submission_id == old.submission_id,
            submission_judgments.c.status != JudgmentStatus.SUPERSEDED,
        )
        await session.execute(replacement.values(status=JudgmentStatus.DONE, final_verdict=None))
        await settle_ordinary_rejudges(session, contest_problem.id)
        assert [task.id for task in await _current_tasks(session, contest_problem)] == [star.id]
        await session.execute(replacement.values(final_verdict=Verdict.AC))
        await settle_ordinary_rejudges(session, contest_problem.id)

    live = await _current_tasks(session, contest_problem)
    assert set((task.team_id, task.type) for task in live) == {
        (earlier.id, TaskType.FIRST_BALLOON),
        (first.id, TaskType.BALLOON),
        (first.id, TaskType.REVOKE_BALLOON),
    }
    retrieval = next(task for task in live if task.type == TaskType.REVOKE_BALLOON)
    assert retrieval.retrieval_delivery_id == star.id
    event = await session.scalar(select(ContestEvent).where(ContestEvent.task_id == retrieval.id))
    assert event is not None
    cause = await session.get(ContestEvent, event.caused_by_event_id)
    assert cause is not None and cause.kind == cause_kind
    assert summarize(event.kind, event.payload) == "Retrieve first-solve balloon (star)"


async def test_star_can_return_to_its_original_delivery(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, admin_user: User
) -> None:
    """Reversing a swap restores both exact deliveries before either retrieval is claimed."""
    await _seed_language(session)
    a = await _team(session, running_contest, "a")
    b = await _team(session, running_contest, "b")
    await _judge(session, contest_problem, a, 60, Verdict.AC)
    early_b = await _judge(session, contest_problem, b, 30, Verdict.WA)
    await _member(session, contest_problem, b, JudgmentStatus.DONE, suffix="-later")
    later_b = await session.scalar(
        select(submissions.c.id).where(submissions.c.team_id == b.id, submissions.c.id != early_b.submission_id)
    )
    await session.execute(submissions.update().where(submissions.c.id == later_b).values(timestamp_seconds=120))
    deliveries = []
    for team, kind in ((a, TaskType.FIRST_BALLOON), (b, TaskType.BALLOON)):
        delivery = await create_balloon_task(
            session, contest=running_contest, problem_id=contest_problem.id, team_id=team.id, task_type=kind
        )
        delivery.acquired_at = delivery.finished_at = datetime.now(UTC)
        deliveries.append(delivery.id)
    await session.flush()
    await override_verdict(session, early_b.submission_id, Verdict.AC, _REASON, admin_user, running_contest)
    live = await _current_tasks(session, contest_problem)
    assert {task.retrieval_delivery_id for task in live if task.type == TaskType.REVOKE_BALLOON} == set(deliveries)
    await override_verdict(session, early_b.submission_id, Verdict.WA, _REASON, admin_user, running_contest)
    assert {task.id for task in await _current_tasks(session, contest_problem)} == set(deliveries)


@pytest.mark.parametrize("candidate_seconds", [60, 601], ids=["pre-freeze", "post-freeze"])
async def test_frozen_first_solve_uses_the_submission_time(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, candidate_seconds: int
) -> None:
    """A normal accepted result transfers the star only for a pre-freeze submission."""
    await _seed_language(session)
    a = await _team(session, running_contest, "a")
    b = await _team(session, running_contest, "b")
    first = await _judge(session, contest_problem, a, 120, Verdict.AC)
    await create_balloon_task_if_needed(session, first.submission_id, running_contest)
    running_contest.start_time = datetime.now(UTC) - timedelta(minutes=20)
    running_contest.stop_updating_scoreboard = 10
    candidate = await _judge(session, contest_problem, b, candidate_seconds, Verdict.AC)
    await create_balloon_task_if_needed(session, candidate.submission_id, running_contest)
    live = await _current_tasks(session, contest_problem)
    if candidate_seconds == 60:
        assert {(task.team_id, task.type) for task in live} == {
            (a.id, TaskType.BALLOON),
            (b.id, TaskType.FIRST_BALLOON),
        }
    else:
        assert [(task.team_id, task.type) for task in live] == [(a.id, TaskType.FIRST_BALLOON)]


async def test_queue_closes_when_a_rejudge_settles_after_the_end(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, admin_user: User
) -> None:
    """Close open retrievals and keep a delivered star when a rejudge settles late."""
    await _seed_language(session)
    a = await _team(session, running_contest, "a")
    b = await _team(session, running_contest, "b")
    old = await _judge(session, contest_problem, a, 60, Verdict.AC)
    earlier = await _judge(session, contest_problem, b, 30, Verdict.AC)
    previous = await create_balloon_task_if_needed(session, old.submission_id, running_contest)
    assert previous is not None and previous.type == TaskType.BALLOON
    previous.acquired_at = previous.finished_at = datetime.now(UTC)
    star = await create_balloon_task_if_needed(session, earlier.submission_id, running_contest)
    assert star is not None and star.type == TaskType.FIRST_BALLOON
    star.acquired_at = star.finished_at = datetime.now(UTC)
    # A loses its regular balloon while the contest is still running.
    await override_verdict(session, old.submission_id, Verdict.WA, _REASON, admin_user, running_contest)
    retrieval = next(
        task for task in await _current_tasks(session, contest_problem) if task.type == TaskType.REVOKE_BALLOON
    )
    assert retrieval.retrieval_delivery_id == previous.id
    await rejudge_submission(
        session, earlier.submission_id, admin_user, running_contest, reason=_REASON, expected_judgment_id=earlier.id
    )
    running_contest.owner_user_id = admin_user.id
    running_contest.start_time = datetime.now(UTC) - timedelta(days=1)
    await session.flush()
    await session.execute(
        submission_judgments.update()
        .where(
            submission_judgments.c.submission_id == earlier.submission_id,
            submission_judgments.c.status != JudgmentStatus.SUPERSEDED,
        )
        .values(status=JudgmentStatus.DONE, final_verdict=Verdict.WA)
    )
    await settle_ordinary_rejudges(session, contest_problem.id)
    assert await conclude_finished_contest_tasks(session) == 1
    assert retrieval.finished_at is not None and retrieval.auto_concluded
    assert {task.id for task in await _current_tasks(session, contest_problem)} == {retrieval.id, star.id}


async def test_override_reconciles_while_an_ordinary_rejudge_is_open(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, admin_user: User
) -> None:
    """Use the previous solve for open rejudges and apply unrelated overrides immediately."""
    await _seed_language(session)
    a = await _team(session, running_contest, "a")
    b = await _team(session, running_contest, "b")
    old = await _judge(session, contest_problem, a, 60, Verdict.AC)
    earlier = await _judge(session, contest_problem, b, 30, Verdict.WA)
    star = await create_balloon_task_if_needed(session, old.submission_id, running_contest)
    assert star is not None and star.type == TaskType.FIRST_BALLOON
    star.acquired_at = star.finished_at = datetime.now(UTC)
    replacement = await rejudge_submission(
        session, old.submission_id, admin_user, running_contest, reason=_REASON, expected_judgment_id=old.id
    )
    await override_verdict(session, earlier.submission_id, Verdict.AC, _REASON, admin_user, running_contest)
    live = await _current_tasks(session, contest_problem)
    assert {(task.team_id, task.type) for task in live} == {
        (a.id, TaskType.BALLOON),
        (a.id, TaskType.REVOKE_BALLOON),
        (b.id, TaskType.FIRST_BALLOON),
    }
    await session.execute(
        submission_judgments.update()
        .where(submission_judgments.c.id == replacement.id)
        .values(status=JudgmentStatus.DONE, autojudge_verdict=Verdict.AC, final_verdict=Verdict.AC)
    )
    # The replacement is final, but settlement has yet to run. The override takes effect now.
    await override_verdict(session, old.submission_id, Verdict.WA, _REASON, admin_user, running_contest)
    remaining = {task.id for task in live if task.type != TaskType.BALLOON}
    assert {task.id for task in await _current_tasks(session, contest_problem)} == remaining
    await settle_ordinary_rejudges(session, contest_problem.id)
    assert {task.id for task in await _current_tasks(session, contest_problem)} == remaining
