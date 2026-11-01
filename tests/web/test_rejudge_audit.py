#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Transactional rejudge audit, actor and reason boundaries."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shared.enumerations import JudgmentStatus, RoleEnum, Verdict
from tests.web.test_judging_service import _make_language, _make_submission_with_judgment, _make_user
from tests.web.test_limit_batch_rejudge_routes import _batch_with_pending_rows
from web.models import (
    Contest,
    Problem,
    ProblemLimitChangeBatch,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    UberAdmin,
    User,
)
from web.services.judging_service import queue_limit_change_batch_rejudges, rejudge_submission


@pytest.fixture(name="rejudge_run")
async def _rejudge_run(
    session: AsyncSession, contest_problem: Problem, team_user: User
) -> tuple[Submission, SubmissionJudgment]:
    """Create a completed submission with a final verdict."""
    return await _make_submission_with_judgment(
        session,
        problem=contest_problem,
        team=team_user,
        language=await _make_language(session),
        status=JudgmentStatus.DONE,
        autojudge_verdict=Verdict.WA,
        final_verdict=Verdict.WA,
    )


@pytest.mark.parametrize("actor_kind", ["chief", "admin", "uberadmin"])
async def test_request_actor_links_and_time(
    session: AsyncSession,
    running_contest: Contest,
    judge_user: User,
    admin_user: User,
    uberadmin: UberAdmin,
    rejudge_run: tuple[Submission, SubmissionJudgment],
    actor_kind: str,
) -> None:
    """Every privileged identity produces exactly one explicit linked request."""
    submission, old = rejudge_run
    running_contest.chief_judge_id = judge_user.id
    actor = {"chief": judge_user, "admin": admin_user, "uberadmin": uberadmin}[actor_kind]
    new = await rejudge_submission(
        session,
        submission.id,
        actor,
        running_contest,
        reason="  Corrected checker input.  ",
        expected_judgment_id=old.id,
    )
    audits = (
        await session.scalars(
            select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
        )
    ).all()
    assert len(audits) == 1
    audit = audits[0]
    assert audit.actor_user_id == (None if actor_kind == "uberadmin" else actor.id)
    assert audit.actor_uberadmin_id == (actor.id if actor_kind == "uberadmin" else None)
    assert audit.judgment_id == new.id and audit.related_judgment_id == old.id
    assert audit.submission_id == submission.id and audit.source_batch_id is None
    assert audit.from_verdict == Verdict.WA and audit.request_origin == "individual"
    assert audit.message == "Corrected checker input."
    assert audit.created_at == new.created_at and audit.timestamp_seconds == new.timestamp_seconds
    assert old.status == JudgmentStatus.SUPERSEDED and new.status == JudgmentStatus.QUEUED


@pytest.mark.parametrize("reason", ["", "   ", "x" * 9, "x" * 501])
async def test_invalid_reason_never_mutates_or_releases_lock(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
    reason: str,
) -> None:
    """Validation happens before any write or external lock release."""
    submission, old = rejudge_run
    runtime = AsyncMock(is_available=True)
    with pytest.raises(HTTPException) as error:
        await rejudge_submission(
            session, submission.id, admin_user, running_contest, runtime, reason=reason, expected_judgment_id=old.id
        )
    assert error.value.status_code == 400
    assert old.status == JudgmentStatus.DONE
    assert len((await session.scalars(select(SubmissionJudgment))).all()) == 1
    assert not (
        await session.scalars(
            select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
        )
    ).all()
    assert not runtime.mock_calls


@pytest.mark.parametrize("length", [10, 500])
async def test_reason_endpoints_are_accepted(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
    length: int,
) -> None:
    """Both inclusive length boundaries are allowed after trimming."""
    submission, old = rejudge_run
    await rejudge_submission(
        session,
        submission.id,
        admin_user,
        running_contest,
        reason=" " + "x" * length + " ",
        expected_judgment_id=old.id,
    )
    audit = await session.scalar(
        select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    assert audit.message == "x" * length


@pytest.mark.parametrize("role", [RoleEnum.JUDGE, RoleEnum.TEAM, RoleEnum.STAFF])
async def test_other_roles_are_forbidden(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    rejudge_run: tuple[Submission, SubmissionJudgment],
    role: RoleEnum,
) -> None:
    """A non-chief judge, team or staff cannot request a rejudge."""
    actor = await _make_user(session, running_contest, uberadmin, "requester", "Requester", role)
    submission, old = rejudge_run
    with pytest.raises(HTTPException) as error:
        await rejudge_submission(
            session,
            submission.id,
            actor,
            running_contest,
            reason="Check the test data.",
            expected_judgment_id=old.id,
        )
    assert error.value.status_code == 403 and old.status == JudgmentStatus.DONE


async def test_wrong_contest_does_not_mutate(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """The submission must belong to the supplied contest."""
    submission, old = rejudge_run
    contest = Contest(id="other", chief_judge_id=None)
    with pytest.raises(HTTPException) as error:
        await rejudge_submission(
            session,
            submission.id,
            admin_user,
            contest,
            reason="Check the test data.",
            expected_judgment_id=old.id,
        )
    assert error.value.status_code == 404 and old.status == JudgmentStatus.DONE


async def test_audit_failure_rolls_back_supersession(
    session: AsyncSession,
    engine: AsyncEngine,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """A failed explicit audit cannot leave a new judgment or superseded original."""
    submission, old = rejudge_run
    submission_id, old_id = submission.id, old.id
    await session.commit()

    updates: list[str] = []

    def record_update(
        connection: object, cursor: object, statement: str, parameters: object, context: object, executemany: bool
    ) -> None:
        if statement.startswith("UPDATE submission_judgments"):
            updates.append(statement)

    def fail_audit(mapper: object, connection: object, target: SubmissionJudgmentAudit) -> None:
        if target.event_type == "REJUDGE_REQUESTED":
            assert updates  # Supersession SQL has already reached the database.
            raise RuntimeError("forced audit failure")

    event.listen(engine.sync_engine, "before_cursor_execute", record_update)
    event.listen(SubmissionJudgmentAudit, "before_insert", fail_audit)
    try:
        with pytest.raises(RuntimeError, match="forced audit failure"):
            await rejudge_submission(
                session,
                submission_id,
                admin_user,
                running_contest,
                reason="Check the test data.",
                expected_judgment_id=old_id,
            )
        await session.rollback()
    finally:
        event.remove(SubmissionJudgmentAudit, "before_insert", fail_audit)
        event.remove(engine.sync_engine, "before_cursor_execute", record_update)
    async with async_sessionmaker(engine, expire_on_commit=False)() as verify:
        judgments = (
            await verify.scalars(select(SubmissionJudgment).where(SubmissionJudgment.submission_id == submission_id))
        ).all()
        assert len(judgments) == 1 and judgments[0].id == old_id and judgments[0].status == JudgmentStatus.DONE
        assert not (
            await verify.scalars(
                select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
            )
        ).all()


@pytest.mark.parametrize("requester", ["admin", "uberadmin"])
async def test_batch_records_click_actor_not_creator(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    uberadmin: UberAdmin,
    team_user: User,
    contest_problem: Problem,
    requester: str,
) -> None:
    """Batch provenance and request identity stay distinct and idempotent."""
    batch_id = await _batch_with_pending_rows(session, running_contest, contest_problem, admin_user, team_user, rows=1)
    batch = await session.get(ProblemLimitChangeBatch, batch_id)
    actor = (
        uberadmin
        if requester == "uberadmin"
        else await _make_user(session, running_contest, uberadmin, "other_admin", "Other Admin", RoleEnum.ADMIN)
    )
    queued = await queue_limit_change_batch_rejudges(
        session, batch, running_contest, actor, None, language_id="python3"
    )
    audit = await session.scalar(
        select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    assert audit.source_batch_id == batch_id and audit.request_origin == "limit_change_batch"
    assert audit.actor_uberadmin_id == (uberadmin.id if requester == "uberadmin" else None)
    assert audit.actor_user_id == (actor.id if requester == "admin" else None)
    assert batch.triggered_by_user_id == admin_user.id
    assert audit.judgment_id == queued[0].id
    assert await queue_limit_change_batch_rejudges(session, batch, running_contest, actor, None) == []


async def test_multiline_browser_reason_is_normalized_before_counting(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """A browser's 500 textarea characters stay 500 after CRLF form submission."""
    submission, old = rejudge_run
    reason = "x" * 249 + "\r\n" + "x" * 250
    await rejudge_submission(
        session, submission.id, admin_user, running_contest, reason=reason, expected_judgment_id=old.id
    )
    audit = await session.scalar(
        select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    assert audit.message == "x" * 249 + "\n" + "x" * 250 and len(audit.message) == 500
