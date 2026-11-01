#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Recovery of a FAILED Web judgment through the audited rejudge service (#364)."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus, RoleEnum, Verdict
from tests.web.test_judging_service import _make_language, _make_submission_with_judgment, _make_user
from tests.web.test_limit_batch_rejudge_routes import _batch_with_pending_rows
from web.models import (
    Contest,
    Problem,
    ProblemLimitChangeBatch,
    ProblemLimitChangeBatchSubmission,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    UberAdmin,
    User,
)
from web.services.judging_service import (
    NoFinalVerdictError,
    RejudgeNotEligibleError,
    StaleRejudgeOriginError,
    queue_limit_change_batch_rejudges,
    rejudge_submission,
)
from web.services.judgment_utils import get_active_judgment, get_current_judgment

REASON = "Fixed the missing test assets."


@pytest.fixture(name="failed_run")
async def _failed_run(
    session: AsyncSession, contest_problem: Problem, team_user: User
) -> tuple[Submission, SubmissionJudgment]:
    """A submission whose only judgment failed internally, with an error and a log."""
    submission, judgment = await _make_submission_with_judgment(
        session,
        problem=contest_problem,
        team=team_user,
        language=await _make_language(session),
        status=JudgmentStatus.FAILED,
    )
    judgment.error_message = "pool exhausted"
    judgment.compile_log = "compiler output"
    await session.flush()
    return submission, judgment


async def _requests(session: AsyncSession) -> list[SubmissionJudgmentAudit]:
    result = await session.scalars(
        select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    return list(result.all())


async def test_failed_recovery_creates_one_linked_successor(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    failed_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """The failed judgment is superseded with its evidence kept, and one queued successor replaces it."""
    submission, old = failed_run
    original_timestamp = submission.timestamp_seconds
    new = await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=old.id
    )
    assert old.status == JudgmentStatus.SUPERSEDED
    assert (old.error_message, old.compile_log) == ("pool exhausted", "compiler output")
    assert new.status == JudgmentStatus.QUEUED
    assert (new.final_verdict, new.error_message, new.attempt_token, new.worker_id) == (None, None, None, None)
    assert submission.timestamp_seconds == original_timestamp
    audit = (await _requests(session))[0]
    assert len(await _requests(session)) == 1
    assert (audit.from_status, audit.to_status, audit.from_verdict) == (
        JudgmentStatus.FAILED,
        JudgmentStatus.QUEUED,
        None,
    )
    assert (audit.related_judgment_id, audit.judgment_id, audit.actor_user_id) == (old.id, new.id, admin_user.id)
    assert audit.message == REASON and audit.request_origin == "individual"
    assert get_current_judgment(submission) is new


async def test_repeated_request_for_the_same_origin_creates_no_second_successor(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    failed_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """A replayed request is stale: the origin was already superseded."""
    submission, old = failed_run
    await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=old.id
    )
    with pytest.raises(StaleRejudgeOriginError):
        await rejudge_submission(
            session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=old.id
        )
    judgments = (await session.scalars(select(SubmissionJudgment))).all()
    assert len(judgments) == 2 and len(await _requests(session)) == 1


async def test_stale_origin_is_rejected_even_after_the_successor_finished(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    failed_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """An old page cannot supersede a successor that already has a verdict."""
    submission, old = failed_run
    new = await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=old.id
    )
    new.status, new.autojudge_verdict, new.final_verdict = JudgmentStatus.DONE, Verdict.AC, Verdict.AC
    await session.flush()
    with pytest.raises(StaleRejudgeOriginError):
        await rejudge_submission(
            session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=old.id
        )
    assert new.status == JudgmentStatus.DONE and len(await _requests(session)) == 1


@pytest.mark.parametrize("status", [JudgmentStatus.QUEUED, JudgmentStatus.DISPATCHED, JudgmentStatus.JUDGING])
async def test_in_progress_judgments_are_not_recoverable(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    contest_problem: Problem,
    team_user: User,
    status: JudgmentStatus,
) -> None:
    """Queued or running work is never replaced."""
    submission, judgment = await _make_submission_with_judgment(
        session, problem=contest_problem, team=team_user, language=await _make_language(session), status=status
    )
    with pytest.raises(RejudgeNotEligibleError):
        await rejudge_submission(
            session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=judgment.id
        )
    assert judgment.status == status and not await _requests(session)


async def test_done_without_verdict_still_awaits_human_confirmation(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    contest_problem: Problem,
    team_user: User,
) -> None:
    """DONE without a final verdict is blocked, not recovered."""
    submission, judgment = await _make_submission_with_judgment(
        session,
        problem=contest_problem,
        team=team_user,
        language=await _make_language(session),
        status=JudgmentStatus.DONE,
        autojudge_verdict=Verdict.WA,
    )
    with pytest.raises(NoFinalVerdictError):
        await rejudge_submission(
            session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=judgment.id
        )
    assert judgment.status == JudgmentStatus.DONE and not await _requests(session)


async def test_missing_origin_is_a_bad_request(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    failed_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """The caller must name the judgment it saw."""
    submission, old = failed_run
    with pytest.raises(HTTPException) as error:
        await rejudge_submission(
            session, submission.id, admin_user, running_contest, reason=REASON, expected_judgment_id=""
        )
    assert error.value.status_code == 400 and old.status == JudgmentStatus.FAILED


@pytest.mark.parametrize("role", [RoleEnum.JUDGE, RoleEnum.TEAM, RoleEnum.STAFF])
async def test_other_roles_cannot_recover(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    failed_run: tuple[Submission, SubmissionJudgment],
    role: RoleEnum,
) -> None:
    """Recovery needs the rejudge permissions."""
    submission, old = failed_run
    actor = await _make_user(session, running_contest, uberadmin, "requester", "Requester", role)
    with pytest.raises(HTTPException) as error:
        await rejudge_submission(
            session, submission.id, actor, running_contest, reason=REASON, expected_judgment_id=old.id
        )
    assert error.value.status_code == 403 and old.status == JudgmentStatus.FAILED


async def test_recovery_in_another_contest_is_not_found(
    session: AsyncSession,
    admin_user: User,
    failed_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """The submission must belong to the contest of the request."""
    submission, old = failed_run
    with pytest.raises(HTTPException) as error:
        await rejudge_submission(
            session,
            submission.id,
            admin_user,
            Contest(id="other", chief_judge_id=None),
            reason=REASON,
            expected_judgment_id=old.id,
        )
    assert error.value.status_code == 404 and old.status == JudgmentStatus.FAILED


async def test_current_judgment_includes_failed_and_breaks_ties_by_id(
    session: AsyncSession, contest_problem: Problem, team_user: User
) -> None:
    """The current judgment keeps FAILED and is deterministic; the active helper still skips it."""
    submission, failed = await _make_submission_with_judgment(
        session,
        problem=contest_problem,
        team=team_user,
        language=await _make_language(session),
        status=JudgmentStatus.FAILED,
    )
    await session.refresh(submission, ["judgments"])
    assert get_active_judgment(submission) is None and get_current_judgment(submission) is failed
    when = datetime.now(UTC) + timedelta(minutes=1)
    first = SubmissionJudgment(id="a" * 36, submission_id=submission.id, status=JudgmentStatus.QUEUED, created_at=when)
    second = SubmissionJudgment(id="b" * 36, submission_id=submission.id, status=JudgmentStatus.QUEUED, created_at=when)
    session.add_all([second, first])
    await session.flush()
    await session.refresh(submission, ["judgments"])
    assert get_current_judgment(submission) is second
    failed.status = first.status = second.status = JudgmentStatus.SUPERSEDED
    assert get_current_judgment(submission) is None


async def test_batch_row_made_stale_by_an_individual_rejudge(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    team_user: User,
    contest_problem: Problem,
) -> None:
    """After an individual rejudge, the batch marks the row stale and creates no second successor."""
    batch_id = await _batch_with_pending_rows(session, running_contest, contest_problem, admin_user, team_user, rows=1)
    batch = await session.get(ProblemLimitChangeBatch, batch_id)
    row = (await session.scalars(select(ProblemLimitChangeBatchSubmission))).one()
    await rejudge_submission(
        session,
        row.submission_id,
        admin_user,
        running_contest,
        reason=REASON,
        expected_judgment_id=row.original_judgment_id,
    )
    assert await queue_limit_change_batch_rejudges(session, batch, running_contest, admin_user, None) == []
    await session.refresh(row)
    assert row.rejudge_status == "STALE"
    assert len((await session.scalars(select(SubmissionJudgment))).all()) == 2
    assert len(await _requests(session)) == 1
