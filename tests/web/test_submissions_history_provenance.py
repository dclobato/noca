#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rejudge origin overlap, current identities, batch creators, and contest isolation."""

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import judgment_recovery_batches, problem_limit_change_batches
from shared.enumerations import JudgmentStatus, RoleEnum
from tests.web.test_rejudge_audit import _rejudge_run  # noqa: F401
from web.models import Contest, Problem, Submission, SubmissionJudgment, SubmissionJudgmentAudit, UberAdmin, User
from web.services.submissions_history_report import LEGACY, build_submissions_history_data


async def test_all_origins_overlap_current_role_and_both_batch_creators(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    uberadmin: UberAdmin,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """Five judgments on one submission count once per origin and once overall."""
    submission, initial = rejudge_run
    limit_id, recovery_id = str(uuid4()), str(uuid4())
    await session.execute(
        insert(problem_limit_change_batches).values(
            id=limit_id,
            contest_id=running_contest.id,
            problem_id=submission.problem_id,
            triggered_by_user_id=admin_user.id,
        )
    )
    await session.execute(
        insert(judgment_recovery_batches).values(
            id=recovery_id,
            contest_id=running_contest.id,
            actor_uberadmin_id=uberadmin.id,
            selection_mode="rows",
            filters={},
        )
    )
    await session.execute(update(User).where(User.id == admin_user.id).values(role=RoleEnum.STAFF))
    previous = initial.id
    for number, origin in enumerate(["individual", "limit_change_batch", "failure_recovery_batch", None], 1):
        identity = str(uuid4())
        await session.execute(
            update(SubmissionJudgment)
            .where(SubmissionJudgment.id == previous)
            .values(
                status=JudgmentStatus.SUPERSEDED,
            )
        )
        await session.execute(
            insert(SubmissionJudgment.__table__).values(
                id=identity,
                submission_id=submission.id,
                status=JudgmentStatus.QUEUED,
                created_at=initial.created_at + timedelta(seconds=number),
            )
        )
        if origin is not None:
            await session.execute(
                insert(SubmissionJudgmentAudit.__table__).values(
                    submission_id=submission.id,
                    judgment_id=identity,
                    related_judgment_id=previous,
                    event_source="WEB",
                    event_type="REJUDGE_REQUESTED",
                    request_origin=origin,
                    actor_user_id=admin_user.id if origin == "individual" else None,
                    actor_uberadmin_id=uberadmin.id if origin != "individual" else None,
                    source_batch_id=limit_id if origin == "limit_change_batch" else None,
                    recovery_batch_id=recovery_id if origin == "failure_recovery_batch" else None,
                    from_status=JudgmentStatus.DONE,
                    to_status=JudgmentStatus.QUEUED,
                    message="Corrected judging inputs",
                    created_at=initial.created_at + timedelta(seconds=number),
                )
            )
        previous = identity
    data = await build_submissions_history_data(session, running_contest)
    assert data["totals"]["rejudged"] == 1
    assert data["totals"]["origins"] == {
        "individual": 1,
        "limit_change_batch": 1,
        "failure_recovery_batch": 1,
        "judging_fix": 0,
        LEGACY: 1,
    }
    requests = [
        event for judgment in data["rows"][0]["judgments"] for event in judgment["events"] if event["kind"] == "rejudge"
    ]
    assert len(requests) == 4
    assert requests[0]["actor_role"] == "STAFF"
    assert requests[1]["batch_creator_display"] == (admin_user.fullname or admin_user.username)
    assert requests[2]["batch_creator_display"] == uberadmin.username
    assert requests[2]["recovery_batch_id"] == recovery_id and requests[2]["actor_role"] == "UBERADMIN"
    assert all(
        requests[3][field] == LEGACY
        for field in ["actor_display", "actor_type", "actor_role", "reason", "request_origin"]
    )


async def test_other_contest_submissions_audits_and_actors_are_excluded(
    session: AsyncSession,
    running_contest: Contest,
    stopped_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """No related graph query can introduce another contest's history or names."""
    submission, judgment = rejudge_run
    problem = Problem(
        contest_id=stopped_contest.id,
        ordinal=1,
        title="Other secret problem",
        color="#000000",
        validator_type=contest_problem.validator_type,
    )
    actor = User(
        contest_id=stopped_contest.id,
        username="secret",
        fullname="Other secret actor",
        role=RoleEnum.TEAM,
        created_by_uberadmin_id=team_user.created_by_uberadmin_id,
        password_hash=team_user.password_hash,
    )
    session.add_all([problem, actor])
    await session.flush()
    await session.execute(
        insert(Submission.__table__).values(
            problem_id=problem.id,
            team_id=actor.id,
            language_id=submission.language_id,
            source_code="secret",
            source_hash="secret",
            source_size_bytes=6,
            timestamp_seconds=1,
        )
    )
    # Even a stale actor reference must not resolve against another contest's users.
    await session.execute(
        insert(SubmissionJudgmentAudit.__table__).values(
            submission_id=submission.id,
            judgment_id=judgment.id,
            event_source="WEB",
            event_type="REJUDGE_REQUESTED",
            request_origin="individual",
            actor_user_id=actor.id,
            from_status=JudgmentStatus.DONE,
            to_status=JudgmentStatus.QUEUED,
        )
    )
    data = await build_submissions_history_data(session, running_contest)
    assert data["totals"]["submissions"] == 1
    assert "Other secret" not in str(data) and "secret actor" not in str(data)
    request = next(event for event in data["rows"][0]["judgments"][0]["events"] if event["kind"] == "rejudge")
    assert request["actor_display"] == LEGACY and request["reason"] == LEGACY
