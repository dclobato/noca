#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rejudge history preserves provenance and never labels team events as rejudge."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus
from tests.web._web_templates import web_templates
from tests.web.test_limit_batch_rejudge_routes import _batch_with_pending_rows
from tests.web.test_rejudge_audit import _rejudge_run  # noqa: F401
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
from web.services.judging_service import get_judging_history, queue_limit_change_batch_rejudges, rejudge_submission
from web.services.judging_service.types import JudgingHistoryResponse


def _render(history: JudgingHistoryResponse) -> str:
    """Render the actual history partial with the existing template environment."""
    env = web_templates().env
    return env.get_template("submissions/_judging_history.html").render(
        judging_history=history,
        contest_minutes=lambda value: value // 60,
        judgmentstatus_badge_classes={},
        judgmentstatus_labels={},
        verdict_badge=lambda value: value,
    )


@pytest.mark.parametrize("actor_kind", ["admin", "uberadmin"])
async def test_explicit_history_and_escaped_html(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    uberadmin: UberAdmin,
    rejudge_run: tuple[Submission, SubmissionJudgment],
    actor_kind: str,
) -> None:
    """Request metadata appears once and free-form reasons are escaped."""
    submission, old = rejudge_run
    actor = admin_user if actor_kind == "admin" else uberadmin
    new = await rejudge_submission(
        session,
        submission.id,
        actor,
        running_contest,
        reason="Correct <script>bad()</script> input",
        expected_judgment_id=old.id,
    )
    history = await get_judging_history(session, submission.id, actor, running_contest)
    entries = [entry for entry in history.entries if entry.kind == "rejudge"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry.actor_id == UUID(actor.id) and entry.actor_type == ("user" if actor_kind == "admin" else "uberadmin")
    assert entry.actor_display == (actor.fullname or actor.username if actor_kind == "admin" else actor.username)
    assert entry.related_judgment_id == UUID(old.id) and entry.judgment_id == UUID(new.id)
    assert entry.request_origin == "individual" and not entry.legacy
    assert entry.verdict is None  # A request has no new verdict yet.
    assert len([entry for entry in history.entries if entry.judgment_id == UUID(new.id)]) == 1
    html = _render(history)
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert old.id in html and new.id in html and "UTC" in html


async def test_legacy_request_is_unavailable_not_system(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """No identities are invented for a predecessor marked superseded."""
    submission, old = rejudge_run
    await rejudge_submission(
        session,
        submission.id,
        admin_user,
        running_contest,
        reason="Review corrected input.",
        expected_judgment_id=old.id,
    )
    await session.execute(
        delete(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    session.expire(submission, ["judgments"])
    history = await get_judging_history(session, submission.id, admin_user, running_contest)
    entry = next(entry for entry in history.entries if entry.kind == "rejudge")
    assert entry.legacy and entry.actor_id is None and entry.reason is None
    assert "Unavailable (legacy record)" in _render(history)


async def test_initial_web_event_and_failed_retry_are_not_rejudges(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """WEB/SUBMISSION_CREATED and an automatic successor never imply a request."""
    submission, original = rejudge_run
    session.add(
        SubmissionJudgmentAudit(
            judgment=original,
            submission_id=submission.id,
            actor_user_id=submission.team_id,
            event_source="WEB",
            event_type="SUBMISSION_CREATED",
            to_status=JudgmentStatus.QUEUED,
        )
    )
    original.status = JudgmentStatus.FAILED
    session.add(
        SubmissionJudgment(
            submission_id=submission.id,
            status=JudgmentStatus.QUEUED,
            created_at=datetime.now(UTC) + timedelta(seconds=1),
        )
    )
    await session.flush()
    history = await get_judging_history(session, submission.id, admin_user, running_contest)
    assert all(entry.kind != "rejudge" for entry in history.entries)


@pytest.mark.parametrize("legacy", [False, True])
async def test_batch_creator_is_separate_from_requester(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    uberadmin: UberAdmin,
    team_user: User,
    contest_problem: Problem,
    legacy: bool,
) -> None:
    """Even an old batch exposes its creator without assigning them the request."""
    batch_id = await _batch_with_pending_rows(session, running_contest, contest_problem, admin_user, team_user, rows=1)
    batch = await session.get(ProblemLimitChangeBatch, batch_id)
    new = (await queue_limit_change_batch_rejudges(session, batch, running_contest, uberadmin, None))[0]
    if legacy:
        await session.execute(
            delete(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
        )
        session.expire(await session.get(Submission, new.submission_id), ["judgments"])
    history = await get_judging_history(session, new.submission_id, admin_user, running_contest)
    entry = next(entry for entry in history.entries if entry.kind == "rejudge")
    assert entry.source_batch_id == UUID(batch_id) and entry.request_origin == "limit_change_batch"
    assert entry.batch_creator_display == (admin_user.fullname or admin_user.username)
    assert entry.actor_id == (None if legacy else UUID(uberadmin.id))
    assert "Batch created by:" in _render(history)


async def test_removed_actor_and_batch_preserve_origin(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    uberadmin: UberAdmin,
    team_user: User,
    contest_problem: Problem,
) -> None:
    """Missing optional references do not turn a request into a system event."""
    batch_id = await _batch_with_pending_rows(session, running_contest, contest_problem, admin_user, team_user, rows=1)
    batch = await session.get(ProblemLimitChangeBatch, batch_id)
    new = (await queue_limit_change_batch_rejudges(session, batch, running_contest, uberadmin, None))[0]
    audit = await session.scalar(
        select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    audit.actor_uberadmin_id = None
    audit.source_batch_id = None
    await session.flush()
    await session.execute(delete(ProblemLimitChangeBatch).where(ProblemLimitChangeBatch.id == batch_id))
    history = await get_judging_history(session, new.submission_id, admin_user, running_contest)
    entry = next(entry for entry in history.entries if entry.kind == "rejudge")
    assert not entry.legacy and entry.actor_id is None and entry.source_batch_id is None
    assert entry.request_origin == "limit_change_batch"
    assert "Unavailable (removed or not restored)" in _render(history)


async def test_explicit_audit_does_not_change_exported_timeline(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """Adding a request audit must not add or alter public timeline events."""
    from web.services.contest_timeline_export_service import build_contest_timeline_report

    submission, old = rejudge_run
    await rejudge_submission(
        session,
        submission.id,
        admin_user,
        running_contest,
        reason="Corrected test data.",
        expected_judgment_id=old.id,
    )
    before = await build_contest_timeline_report(session, running_contest)
    await session.execute(
        delete(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    )
    # Drop relationship caches so the export actually observes removal.
    session.expire(submission, ["judgments"])
    after = await build_contest_timeline_report(session, running_contest)
    assert before == after


async def test_dispatch_worker_is_monospaced_and_reasons_start_flush(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """The worker name renders as code, and no reason cell opens with a blank line."""
    submission, original = rejudge_run
    for message, to_status in (
        ("Worker judge-01.autojudge dispatched judgment", JudgmentStatus.DISPATCHED),
        ("Worker finalized judgment", JudgmentStatus.DONE),
    ):
        session.add(
            SubmissionJudgmentAudit(
                judgment=original,
                submission_id=submission.id,
                event_source="WORKER",
                event_type="STATUS_CHANGE",
                from_status=JudgmentStatus.QUEUED,
                to_status=to_status,
                message=message,
            )
        )
    await session.flush()
    history = await get_judging_history(session, submission.id, admin_user, running_contest)
    workers = {entry.reason: entry.worker_name for entry in history.entries if entry.reason}
    assert workers["Worker judge-01.autojudge dispatched judgment"] == "judge-01.autojudge"
    assert workers["Worker finalized judgment"] is None
    html = _render(history)
    assert '<td class="small rejudge-reason">Worker <code>judge-01.autojudge</code> dispatched judgment</td>' in html
    assert '<td class="small rejudge-reason">Worker finalized judgment</td>' in html
