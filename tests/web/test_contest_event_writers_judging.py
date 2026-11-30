#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest events written by rejudges, recovery batches and overrides (#391)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus, ProblemValidatorType, Verdict
from tests.web.test_judging_service import _make_language, _make_submission_with_judgment
from tests.web.test_limit_batch_rejudge_routes import _batch_with_pending_rows
from web.models import (
    Clarification,
    Contest,
    ContestEvent,
    Problem,
    ProblemLimitChangeBatch,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    User,
    VerdictOverride,
)
from web.services.judging_service import (
    JudgmentNotDoneError,
    RejudgeNotEligibleError,
    override_verdict,
    queue_limit_change_batch_rejudges,
    rejudge_submission,
)
from web.services.judging_service.failure_recovery_confirm import confirm_recovery_batch
from web.services.judging_service.failure_recovery_prepare import prepare_recovery_batch
from web.services.judging_service.failure_selection import FailureFilters

REASON = "Team A reported a wrong test case."


async def _events(session: AsyncSession) -> list[ContestEvent]:
    return list((await session.scalars(select(ContestEvent).order_by(ContestEvent.created_at))).all())


async def _done(session: AsyncSession, problem: Problem, team: User, verdict: Verdict = Verdict.WA):
    return await _make_submission_with_judgment(
        session,
        problem=problem,
        team=team,
        language=await _make_language(session),
        status=JudgmentStatus.DONE,
        autojudge_verdict=verdict,
        final_verdict=verdict,
    )


async def test_individual_rejudge_writes_one_public_event_and_links_its_audits(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """One REJUDGE event; the explicit request and the transitions it caused link to it."""
    submission, old = await _done(session, contest_problem, team_user)
    new = await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=old.id
    )
    await session.commit()

    (event,) = await _events(session)
    assert event.kind == "REJUDGE" and event.visibility == "public"
    assert (event.submission_id, event.problem_id, event.team_id) == (submission.id, contest_problem.id, team_user.id)
    assert event.reason == REASON and event.reason_category == "other"
    assert event.payload == {
        "public": {"submission_count": 1},
        "staff": {"from_status": "DONE", "from_verdict": "WA", "recovery": False},
    }
    audits = (await session.scalars(select(SubmissionJudgmentAudit))).all()
    linked = {(audit.judgment_id, audit.event_type) for audit in audits if audit.contest_event_id == event.id}
    assert (new.id, "REJUDGE_REQUESTED") in linked
    assert (old.id, "updated") in linked and (new.id, "created") in linked
    ordinary = [audit for audit in audits if audit.judgment_id == old.id and audit.event_type == "created"]
    assert ordinary and all(audit.contest_event_id is None for audit in ordinary)


async def test_recovery_of_a_failed_judgment_is_flagged(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    submission, old = await _make_submission_with_judgment(
        session,
        problem=contest_problem,
        team=team_user,
        language=await _make_language(session),
        status=JudgmentStatus.FAILED,
    )
    await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=old.id
    )
    (event,) = await _events(session)
    assert event.payload["staff"] == {"from_status": "FAILED", "from_verdict": None, "recovery": True}


async def test_refused_rejudge_writes_nothing(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """A judgment still in flight is refused before any event exists."""
    submission, judgment = await _make_submission_with_judgment(
        session,
        problem=contest_problem,
        team=team_user,
        language=await _make_language(session),
        status=JudgmentStatus.JUDGING,
    )
    with pytest.raises(RejudgeNotEligibleError):
        await rejudge_submission(
            session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=judgment.id
        )
    assert await _events(session) == []


async def test_rolled_back_rejudge_leaves_no_event_and_no_audit(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    submission, old = await _done(session, contest_problem, team_user)
    await session.commit()
    await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=old.id
    )
    await session.rollback()
    assert await _events(session) == []
    requested = await session.scalars(
        select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    assert requested.all() == []


async def test_override_is_a_staff_event_linked_from_the_override_and_its_transition(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    submission, judgment = await _done(session, contest_problem, team_user)
    override = await override_verdict(session, submission.id, Verdict.AC, REASON, admin_user, running_contest)
    event, balloon_created = await _events(session)
    assert event.kind == "VERDICT_OVERRIDE" and event.visibility == "staff"
    assert event.payload["staff"] == {"original_verdict": "WA", "new_verdict": "AC"}
    assert override.contest_event_id == event.id
    assert balloon_created.kind == "BALLOON_TASK_ADJUSTED" and balloon_created.caused_by_event_id == event.id
    hook_rows = await session.scalars(
        select(SubmissionJudgmentAudit).where(
            SubmissionJudgmentAudit.judgment_id == judgment.id, SubmissionJudgmentAudit.to_verdict == Verdict.AC
        )
    )
    assert [row.contest_event_id for row in hook_rows] == [event.id]


async def test_rejudge_of_an_overridden_judgment_records_the_superseded_override(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """Override, then rejudge: the rejudge's consequence names the override's verdicts."""
    submission, judgment = await _done(session, contest_problem, team_user)
    await override_verdict(session, submission.id, Verdict.AC, REASON, admin_user, running_contest)
    await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=judgment.id
    )
    override_event, balloon_created, rejudge, superseded = await _events(session)
    assert (override_event.kind, rejudge.kind, superseded.kind) == (
        "VERDICT_OVERRIDE",
        "REJUDGE",
        "OVERRIDE_SUPERSEDED",
    )
    assert balloon_created.kind == "BALLOON_TASK_ADJUSTED" and balloon_created.caused_by_event_id == override_event.id
    assert superseded.caused_by_event_id == rejudge.id and superseded.visibility == "staff"
    assert superseded.payload["staff"]["original_verdict"] == "WA"
    assert superseded.payload["staff"]["new_verdict"] == "AC"


async def test_override_after_a_rejudge_is_refused_without_an_event(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """Rejudge, then override: the new judgment is queued, so the override is refused."""
    submission, judgment = await _done(session, contest_problem, team_user)
    await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=judgment.id
    )
    with pytest.raises(JudgmentNotDoneError):
        await override_verdict(session, submission.id, Verdict.AC, REASON, admin_user, running_contest)
    assert [event.kind for event in await _events(session)] == ["REJUDGE"]
    assert (await session.scalars(select(VerdictOverride))).all() == []


async def test_limit_batch_writes_one_event_with_the_persisted_count(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    batch_id = await _batch_with_pending_rows(session, running_contest, contest_problem, admin_user, team_user, rows=3)
    batch = await session.get(ProblemLimitChangeBatch, batch_id)
    assert batch is not None
    queued = await queue_limit_change_batch_rejudges(session, batch, running_contest, admin_user, None)
    await session.commit()
    session.expire_all()

    (event,) = await _events(session)
    assert len(queued) == 3
    assert event.kind == "REJUDGE_LIMIT_BATCH" and event.reason_category == "limits"
    assert event.payload == {"public": {"language": "all", "queued_count": 3}, "staff": {"batch_id": batch_id}}
    requests = await session.scalars(
        select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    assert {row.contest_event_id for row in requests} == {event.id}


async def test_limit_batch_with_only_stale_rows_writes_nothing(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    batch_id = await _batch_with_pending_rows(session, running_contest, contest_problem, admin_user, team_user, rows=1)
    for judgment in (await session.scalars(select(SubmissionJudgment))).all():
        judgment.final_verdict = Verdict.AC
    await session.flush()
    batch = await session.get(ProblemLimitChangeBatch, batch_id)
    assert batch is not None
    assert await queue_limit_change_batch_rejudges(session, batch, running_contest, admin_user, None) == []
    assert await _events(session) == []


async def test_recovery_batch_spanning_problems_snapshots_each_problem(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    second = Problem(
        contest_id=running_contest.id,
        title="Second",
        ordinal=2,
        color="#00ff00",
        validator_type=ProblemValidatorType.STANDARD,
    )
    session.add(second)
    await session.flush()
    language = await _make_language(session)
    for problem in (contest_problem, second):
        await _make_submission_with_judgment(
            session, problem=problem, team=team_user, language=language, status=JudgmentStatus.FAILED
        )
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    expected_ids = sorted([contest_problem.id, second.id])
    await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=REASON)
    await session.commit()
    session.expire_all()

    (event,) = await _events(session)
    assert event.kind == "REJUDGE_RECOVERY_BATCH" and event.visibility == "public" and event.problem_id is None
    assert event.payload["public"] == {
        "problems": [{"letter": "A", "title": "Test Problem A"}, {"letter": "B", "title": "Second"}],
        "recovered_count": 2,
    }
    assert event.payload["staff"]["problem_ids"] == expected_ids
    assert event.payload["staff"]["skipped_count"] == 0
    (additional,) = event.payload["staff"]["additional_announcements"]
    assert event.clarification_id and additional["problem_id"] in expected_ids
    notices = (
        await session.scalars(
            select(Clarification).where(Clarification.id.in_([event.clarification_id, additional["clarification_id"]]))
        )
    ).all()
    assert {notice.problem_id for notice in notices} == set(expected_ids)
    assert all(notice.is_announcement and notice.team_id is None for notice in notices)


async def test_recovery_batch_recovering_nothing_writes_nothing(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """Items skipped because they were recovered meanwhile never create the event."""
    submission, judgment = await _make_submission_with_judgment(
        session,
        problem=contest_problem,
        team=team_user,
        language=await _make_language(session),
        status=JudgmentStatus.FAILED,
    )
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=judgment.id
    )
    await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=REASON)
    assert [event.kind for event in await _events(session)] == ["REJUDGE"]
