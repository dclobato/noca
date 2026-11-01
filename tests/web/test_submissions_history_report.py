#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Complete history snapshots, ownership, totals, and fixed query counts."""

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import event, insert, update
from sqlalchemy.ext.asyncio import AsyncSession

from renderer.page import build_page
from shared.db_schema import judge_case_attempts, judge_dispatches
from shared.enumerations import JudgmentStatus, Verdict
from tests.web.test_contest_report_query_service import _add_judgment, _add_submission, _make_language
from tests.web.test_rejudge_audit import _rejudge_run  # noqa: F401
from web.models import (
    Contest,
    HumanSubmissionConfirmation,
    Problem,
    Submission,
    SubmissionJudgment,
    User,
    VerdictOverride,
)
from web.services.judging_service import rejudge_submission
from web.services.submissions_history_report import LEGACY, build_submissions_history_data, submissions_history_spec


async def _dispatch(session: AsyncSession, judgment: SubmissionJudgment, number: int, **values: object) -> str:
    """Persist a real dispatch with independently controlled terminal evidence."""
    dispatch_id = str(uuid4())
    await session.execute(
        insert(judge_dispatches).values(
            id=dispatch_id,
            submission_judgment_id=judgment.id,
            attempt_token=f"attempt-{number}",
            worker_id=f"worker-{number}",
            judge_mode="standard",
            queued_at=judgment.created_at,
            queued_at_source="created",
            dispatched_at=judgment.created_at + timedelta(seconds=number),
            state="abandoned",
            **values,
        )
    )
    return dispatch_id


async def test_abandoned_and_successful_attempts_keep_their_own_results(
    session: AsyncSession,
    running_contest: Contest,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """A reaped attempt has no invented end or later verdict; last cases are local."""
    submission, judgment = rejudge_run
    await session.execute(
        update(Submission)
        .where(Submission.id == submission.id)
        .values(
            timestamp_seconds=775,
            created_at=running_contest.start_time + timedelta(seconds=775),
        )
    )
    await session.execute(
        update(SubmissionJudgment)
        .where(SubmissionJudgment.id == judgment.id)
        .values(
            attempt_token="attempt-2",
            compile_log="<script>" + "x" * 2100,
        )
    )
    first = await _dispatch(session, judgment, 1, end_reason="superseded")
    second = await _dispatch(
        session, judgment, 2, end_reason="verdict", finished_at=judgment.created_at + timedelta(seconds=7)
    )
    await session.execute(update(judge_dispatches).where(judge_dispatches.c.id == second).values(state="completed"))
    for dispatch, ordinal, verdict in [(first, 1, Verdict.AC), (second, 1, Verdict.AC), (second, 2, Verdict.WA)]:
        await session.execute(
            insert(judge_case_attempts).values(
                dispatch_id=dispatch,
                test_case_ordinal=ordinal,
                attempt_number=1,
                started_at=judgment.created_at,
                finished_at=judgment.created_at + timedelta(seconds=ordinal),
                duration_ms=100,
                verdict=verdict,
            )
        )
    data = await build_submissions_history_data(session, running_contest)
    assert data["rows"][0]["elapsed"] == "00:12:55 (12 minutes)"
    assert data["rows"][0]["when"].startswith("00:12:55 (12 minutes) - ")
    assert data["rows"][0]["problem"].startswith("A - ")
    assert " - " in data["rows"][0]["language"]
    attempts = data["rows"][0]["judgments"][0]["dispatches"]
    assert [attempt["id"] for attempt in attempts] == [first, second]
    assert attempts[0]["result"] == "Not recorded" and attempts[0]["execution_seconds"] is None
    assert attempts[0]["finished"] == "End time unavailable" and attempts[0]["last_case"]["verdict"] == "AC"
    assert attempts[1]["result"] == "WA" and attempts[1]["last_case"]["ordinal"] == 2
    assert attempts[1]["execution_seconds"] == 5 and attempts[1]["queue_seconds"] == 2
    assert attempts[1]["queue_time"] == "00:00:02 (0 minutes)"
    assert attempts[1]["execution_time"] == "00:00:05 (0 minutes)"
    assert attempts[0]["execution_time"] == "Unavailable"
    assert " minutes) - " in attempts[1]["started"]
    assert data["totals"]["dispatches"] == 2 and data["totals"]["judgments"] == 1
    html = build_page(
        submissions_history_spec(running_contest, data, base_url="https://contest.test/prefix/", brand_name="NOCA")
    )
    assert f"https://contest.test/prefix/c/{running_contest.login_slug}/submissions/{submission.id}/review" in html
    assert "[truncated]" in html and "&lt;script&gt;" in html and "<script>xxx" not in html
    assert "00:00:02 (0 minutes)" in html and "00:00:05 (0 minutes)" in html


async def test_recovered_failure_current_hold_and_distinct_union(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """Replacing FAILED preserves evidence; overlapping problems count once overall."""
    submission, old = rejudge_run
    old.status = JudgmentStatus.FAILED
    old.error_message = "Broken validator"
    await session.flush()
    new = await rejudge_submission(
        session,
        submission.id,
        admin_user,
        running_contest,
        reason="Recover repaired validator",
        expected_judgment_id=old.id,
    )
    await session.execute(
        update(SubmissionJudgment)
        .where(SubmissionJudgment.id == new.id)
        .values(
            held_at=new.created_at,
            hold_reason="retry_exhausted",
            last_operational_reason="sandbox_failure",
            operational_attempt_count=3,
        )
    )
    data = await build_submissions_history_data(session, running_contest)
    assert data["totals"]["historical_failure"] == data["totals"]["current_hold"] == data["totals"]["problems"] == 1
    assert data["totals"]["current_retry"] == 0
    assert data["totals"]["rejudged"] == data["totals"]["origins"]["individual"] == 1
    assert data["rows"][0]["judgments"][0]["historical_failure"]
    request = next(event for event in data["rows"][0]["judgments"][1]["events"] if event["kind"] == "rejudge")
    assert request["actor_role"] == admin_user.role.value
    assert request["related_judgment_id"] == old.id


async def test_legacy_awaiting_retry_and_confirmation_reasons(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    judge_user: User,
) -> None:
    """Distinguish initial dispatch absence, legacy history, and operational retry."""
    language = await _make_language(session)
    first = await _add_submission(session, problem=contest_problem, team=team_user, language=language, seconds=1)
    queued = await _add_judgment(session, first, status=JudgmentStatus.QUEUED, verdict=None, offset_seconds=1)
    second = await _add_submission(session, problem=contest_problem, team=team_user, language=language, seconds=2)
    done = await _add_judgment(session, second, status=JudgmentStatus.DONE, verdict=Verdict.AC, offset_seconds=1)
    await session.execute(
        insert(HumanSubmissionConfirmation.__table__).values(
            judgment_id=done.id,
            judge_id=judge_user.id,
            confirmed_verdict=Verdict.AC,
            is_chief_confirmation=True,
        )
    )
    await session.execute(
        insert(VerdictOverride.__table__).values(
            judgment_id=done.id,
            submission_id=second.id,
            overridden_by=judge_user.id,
            original_verdict=Verdict.AC,
            new_verdict=Verdict.WA,
            reason="Recorded override reason",
        )
    )
    data = await build_submissions_history_data(session, running_contest)
    assert data["rows"][0]["judgments"][0]["dispatch_notice"] == "Awaiting dispatch"
    assert data["rows"][1]["judgments"][0]["dispatch_notice"] == LEGACY
    events = data["rows"][1]["judgments"][0]["events"]
    assert next(event for event in events if event["kind"] == "chief_confirmation")["reason"] == "N/A"
    assert next(event for event in events if event["kind"] == "override")["reason"] == "Recorded override reason"
    await session.execute(
        update(SubmissionJudgment)
        .where(SubmissionJudgment.id == queued.id)
        .values(
            retry_not_before=queued.created_at,
            last_operational_reason="worker_crashed",
            operational_attempt_count=1,
        )
    )
    data = await build_submissions_history_data(session, running_contest)
    assert data["totals"]["current_retry"] == data["totals"]["problems"] == 1
    assert data["rows"][0]["judgments"][0]["dispatch_notice"] == LEGACY


async def test_query_count_constant_above_selectin_batch_size(
    session: AsyncSession,
    running_contest: Contest,
    rejudge_run: tuple[Submission, SubmissionJudgment],
) -> None:
    """More than 500 submissions/judgments do not add SQL statements or load sources."""
    submission, judgment = rejudge_run
    connection = await session.connection()
    statements: list[str] = []

    def capture(conn: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await build_submissions_history_data(session, running_contest)
        count = len(statements)
        for index in range(501):
            identity = str(uuid4())
            await session.execute(
                insert(Submission.__table__).values(
                    id=identity,
                    problem_id=submission.problem_id,
                    team_id=submission.team_id,
                    language_id=submission.language_id,
                    source_code="NEVER_LOAD_SOURCE",
                    source_hash=str(index),
                    source_size_bytes=1,
                    timestamp_seconds=index,
                )
            )
            judgment_id = str(uuid4())
            await session.execute(
                insert(SubmissionJudgment.__table__).values(
                    id=judgment_id,
                    submission_id=identity,
                    status=JudgmentStatus.QUEUED,
                )
            )
            for _attempt_number in range(2):
                await session.execute(
                    insert(judge_dispatches).values(
                        submission_judgment_id=judgment_id,
                        attempt_token=str(uuid4()),
                        judge_mode="standard",
                        queued_at=judgment.created_at,
                        queued_at_source="created",
                        dispatched_at=judgment.created_at,
                        state="abandoned",
                    )
                )
        statements.clear()
        result = await build_submissions_history_data(session, running_contest)
        assert len(statements) == count
        assert len(result["rows"]) == result["totals"]["submissions"] == 502
        assert result["totals"]["dispatches"] == 1002
        assert all("submissions.source_code" not in sql for sql in statements)
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", capture)
