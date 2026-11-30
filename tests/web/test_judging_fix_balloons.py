#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Balloon reconciliation across overlapping fixes and later acceptances."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind, ContestEventVisibility
from shared.db_schema import submission_judgments
from shared.enumerations import JudgmentStatus, TaskType, Verdict
from tests.web.test_contest_admin_problem_checker import _seed_language
from tests.web.test_contest_admin_problem_judgment import _make_problem, _page, client, upcoming_contest  # noqa: F401
from tests.web.test_judging_data_fix import _enable_auth_throttle_runtime, _fix_data, _member, _team  # noqa: F401
from web.models import Contest, ContestEvent
from web.models.contest import Task
from web.services.judging_service.fix_completion import active_judging_fix_generations, settle_problem_fixes
from web.services.task_service import create_balloon_task


async def test_overlapping_fixes_wait_for_current_judgments_and_keep_remaining_ac(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    """Retain delivery for a team that still has one AC after both fixes."""
    problem = await _make_problem(session, upcoming_contest)
    await _seed_language(session)
    team = await _team(session, upcoming_contest, "multi_ac")
    other = await _team(session, upcoming_contest, "failed")
    originals = [
        await _member(session, problem, team, JudgmentStatus.DONE),
        await _member(session, problem, team, JudgmentStatus.DONE, suffix="-second"),
        await _member(session, problem, other, JudgmentStatus.DONE),
    ]
    submission_ids = [judgment.submission_id for judgment in originals]
    delivery = await create_balloon_task(
        session, contest=upcoming_contest, problem_id=problem.id, team_id=team.id, task_type=TaskType.FIRST_BALLOON
    )
    await create_balloon_task(session, contest=upcoming_contest, problem_id=problem.id, team_id=other.id)
    delivery_id = delivery.id
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=10)
    await session.commit()
    for data in ("first changed input", "second changed input"):
        response = await client.post(_page(problem.id), data=_fix_data(problem, 3, tc_in_0=data))
        assert response.status_code == 303
        await session.refresh(problem)
    assert await active_judging_fix_generations(session, upcoming_contest.id) == {problem.id: 2}

    current = submission_judgments.update().where(
        submission_judgments.c.status != JudgmentStatus.SUPERSEDED,
        submission_judgments.c.submission_id.in_(submission_ids),
    )
    await session.execute(current.values(held_at=datetime.now(UTC), test_data_generation=2))
    assert not await settle_problem_fixes(session, problem.id)
    await session.execute(current.values(status=JudgmentStatus.DONE, held_at=None))
    assert not await settle_problem_fixes(session, problem.id)
    for submission_id, status, verdict in zip(
        submission_ids,
        (JudgmentStatus.DONE, JudgmentStatus.DONE, JudgmentStatus.FAILED),
        (Verdict.WA, Verdict.AC, None),
        strict=True,
    ):
        await session.execute(
            current.where(submission_judgments.c.submission_id == submission_id).values(
                status=status,
                final_verdict=verdict,
            )
        )
    assert await settle_problem_fixes(session, problem.id)
    tasks = (await session.scalars(select(Task).where(Task.problem_id == problem.id))).all()
    assert [(task.id, task.balloon_revoked) for task in tasks] == [(delivery_id, False)]
    completed = (
        await session.scalars(
            select(ContestEvent.caused_by_event_id).where(
                ContestEvent.problem_id == problem.id,
                ContestEvent.kind == ContestEventKind.JUDGING_FIX_COMPLETED,
            )
        )
    ).all()
    assert len(completed) == len(set(completed)) == 2


@pytest.mark.parametrize(("acquired", "earlier_acceptance"), [(False, False), (False, True), (True, False)])
async def test_new_acceptance_after_fix_resolves_unclaimed_collection(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    acquired: bool,
    earlier_acceptance: bool,
) -> None:
    """A regular acceptance only withdraws collection that staff have yet to acquire."""
    from web.services.judging_service.rejudge import create_balloon_task_if_needed

    problem = await _make_problem(session, upcoming_contest)
    await _seed_language(session)
    team = await _team(session, upcoming_contest, "new_ac")
    delivery = await create_balloon_task(
        session, contest=upcoming_contest, problem_id=problem.id, team_id=team.id, task_type=TaskType.FIRST_BALLOON
    )
    delivery.balloon_revoked = True
    revocation = await create_balloon_task(
        session, contest=upcoming_contest, problem_id=problem.id, team_id=team.id, task_type=TaskType.REVOKE_BALLOON
    )
    revocation.retrieval_delivery_id = delivery.id
    if acquired:
        revocation.acquired_at = datetime.now(UTC)
    if earlier_acceptance:
        earlier = await _team(session, upcoming_contest, "earlier_ac")
        await _member(session, problem, earlier, JudgmentStatus.DONE)
        await create_balloon_task(
            session,
            contest=upcoming_contest,
            problem_id=problem.id,
            team_id=earlier.id,
            task_type=TaskType.FIRST_BALLOON,
        )
    judgment = await _member(session, problem, team, JudgmentStatus.DONE)
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=5)
    await session.flush()

    replacement = await create_balloon_task_if_needed(session, judgment.submission_id, upcoming_contest)
    await session.refresh(revocation)
    await session.refresh(delivery)
    assert revocation.balloon_revoked is (not acquired and not earlier_acceptance)
    assert delivery.balloon_revoked is (acquired or earlier_acceptance)
    if acquired or earlier_acceptance:
        assert replacement is not None
        assert replacement.type == (TaskType.BALLOON if earlier_acceptance else TaskType.FIRST_BALLOON)
    else:
        assert replacement is None
        assert delivery.type == TaskType.FIRST_BALLOON


@pytest.mark.parametrize("scenario", ["lose_first", "earlier_becomes_ac", "keep_later_ac"])
@pytest.mark.parametrize("star_state", ["unclaimed", "released", "delivered"])
@pytest.mark.parametrize("regular_state", ["absent", "unclaimed", "delivered"])
async def test_fix_reconciles_first_solve(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    scenario: str,
    star_state: str,
    regular_state: str,
) -> None:
    """Settle a real fix and compare the queue, scoreboard winner and audit."""
    from shared.db_schema import submissions
    from web.services.first_solve_service import first_accepted_submission_ids_by_problem

    problem = await _make_problem(session, upcoming_contest)
    await _seed_language(session)
    old_team = await _team(session, upcoming_contest, "old_star")
    new_team = await _team(session, upcoming_contest, "new_star")
    old_first = await _member(session, problem, old_team, JudgmentStatus.DONE)
    new_first = await _member(session, problem, new_team, JudgmentStatus.DONE)
    old_later = await _member(session, problem, old_team, JudgmentStatus.DONE, suffix="-later")
    earlier = scenario == "earlier_becomes_ac"
    for judgment, seconds in ((old_first, 60), (new_first, 30 if earlier else 90), (old_later, 120)):
        await session.execute(
            submissions.update().where(submissions.c.id == judgment.submission_id).values(timestamp_seconds=seconds)
        )
    if earlier:
        await session.execute(
            submission_judgments.update()
            .where(submission_judgments.c.id == new_first.id)
            .values(final_verdict=Verdict.WA)
        )
    old_star = await create_balloon_task(
        session, contest=upcoming_contest, problem_id=problem.id, team_id=old_team.id, task_type=TaskType.FIRST_BALLOON
    )
    now = datetime.now(UTC)
    if star_state != "unclaimed":
        old_star.acquired_at = now
    if star_state == "delivered":
        old_star.finished_at = now
    expected_retrievals = {}
    if star_state != "unclaimed":
        expected_retrievals[old_star.id] = TaskType.FIRST_BALLOON
    if regular_state != "absent":
        regular = await create_balloon_task(
            session, contest=upcoming_contest, problem_id=problem.id, team_id=new_team.id
        )
        if regular_state == "delivered":
            regular.acquired_at = regular.finished_at = now
            expected_retrievals[regular.id] = TaskType.BALLOON
    upcoming_contest.start_time = now - timedelta(minutes=10)
    await session.commit()
    assert (await first_accepted_submission_ids_by_problem(session, upcoming_contest))[
        problem.id
    ] == old_first.submission_id

    assert (await client.post(_page(problem.id), data=_fix_data(problem, 3))).status_code == 303
    await session.refresh(problem)
    for judgment, verdict in (
        (old_first, Verdict.AC if earlier else Verdict.WA),
        (new_first, Verdict.AC),
        (old_later, Verdict.WA if scenario == "lose_first" else Verdict.AC),
    ):
        await session.execute(
            submission_judgments.update()
            .where(
                submission_judgments.c.status != JudgmentStatus.SUPERSEDED,
                submission_judgments.c.submission_id == judgment.submission_id,
            )
            .values(status=JudgmentStatus.DONE, final_verdict=verdict, test_data_generation=problem.artifact_generation)
        )
    assert await settle_problem_fixes(session, problem.id)
    assert not await settle_problem_fixes(session, problem.id)
    assert (await first_accepted_submission_ids_by_problem(session, upcoming_contest))[
        problem.id
    ] == new_first.submission_id

    rows = (
        await session.scalars(
            select(Task).where(Task.problem_id == problem.id).execution_options(populate_existing=True)
        )
    ).all()
    live = [task for task in rows if not task.balloon_revoked]
    deliveries = [(task.team_id, task.type) for task in live if task.type != TaskType.REVOKE_BALLOON]
    expected = [(new_team.id, TaskType.FIRST_BALLOON)]
    if scenario != "lose_first":
        expected.append((old_team.id, TaskType.BALLOON))
    assert sorted(deliveries) == sorted(expected)
    retrievals = {task.id: task.retrieval_delivery_id for task in live if task.type == TaskType.REVOKE_BALLOON}
    assert len(retrievals) == len(expected_retrievals)
    assert set(retrievals.values()) == set(expected_retrievals)
    events = (
        await session.scalars(
            select(ContestEvent).where(
                ContestEvent.problem_id == problem.id, ContestEvent.kind == ContestEventKind.BALLOON_REVOKED
            )
        )
    ).all()
    assert len(events) == len(retrievals)
    for event in events:
        assert event.visibility == ContestEventVisibility.STAFF
        assert event.payload["staff"]["task"]["balloon_type"] == expected_retrievals[retrievals[event.task_id]]
        cause = await session.get(ContestEvent, event.caused_by_event_id)
        assert cause is not None and cause.kind == ContestEventKind.JUDGING_FIX_STARTED
