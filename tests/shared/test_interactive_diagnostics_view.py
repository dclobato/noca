#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Read model of the judge diagnostics history (#340, #347)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import submission_interactive_attempts, submission_judgments
from shared.enumerations import JudgmentStatus, ProblemValidatorType, Verdict
from shared.services.judge_diagnostics_model import dispatch_progress, retained_transcript_notice
from shared.services.judge_diagnostics_view import (
    build_judgment_diagnostics,
    dispatch_belongs_to_judgment,
    load_dispatch_cases,
)
from tests.interactive_diagnostics_seeds import (
    BASE_TIME,
    insert_cases,
    insert_dispatch,
    make_interactive_contest_judgment,
)
from web.models.contest import Contest
from web.models.users import User

OWNER = "submission_judgment_id"


# ── Pure rules ─────────────────────────────────────────────────────────────


def test_completed_counts_only_decisive_outcomes_and_never_infers_starts() -> None:
    progress = dispatch_progress(
        [(1, 1, Verdict.AC, None), (2, 1, Verdict.AC, None), (3, 1, None, None)], state="active", total_cases=10
    )

    assert progress.completed == 2
    assert progress.retry_pending == 1
    assert "retry is pending" in progress.note


def test_a_retry_that_was_never_written_reads_as_not_recorded_once_the_dispatch_ended() -> None:
    progress = dispatch_progress([(1, 1, None, None)], state="abandoned", total_cases=3)

    assert progress.completed == 0
    assert "no retry was recorded" in progress.note


def test_a_second_attempt_settles_the_case_even_without_a_verdict() -> None:
    progress = dispatch_progress([(1, 1, None, None), (1, 2, None, None)], state="active", total_cases=3)

    assert (progress.completed, progress.retry_pending, progress.stopped) == (1, 0, True)
    assert "Stopped at case 1" in progress.note
    assert "Finishing" in progress.note


def test_an_early_stop_does_not_claim_another_case_is_running() -> None:
    progress = dispatch_progress(
        [(1, 1, Verdict.AC, None), (2, 1, Verdict.WA, None)], state="completed", total_cases=133
    )

    assert progress.stopped
    assert progress.note == "Stopped at case 2."


def test_every_case_recorded_while_the_terminal_write_is_pending() -> None:
    progress = dispatch_progress([(1, 1, Verdict.AC, None), (2, 1, Verdict.AC, None)], state="active", total_cases=2)

    assert progress.completed == 2
    assert "Finishing" in progress.note
    assert "may be in progress" not in progress.note


def test_an_abandoned_dispatch_states_only_what_is_known() -> None:
    progress = dispatch_progress([(1, 1, Verdict.AC, None)] * 1, state="abandoned", total_cases=133)

    assert progress.completed == 1
    assert "may have been running" in progress.note


def test_running_dispatch_says_starts_are_not_recorded() -> None:
    progress = dispatch_progress([(1, 1, Verdict.AC, None)], state="active", total_cases=133)

    assert "starts are not recorded" in progress.note


@pytest.mark.parametrize(
    ("rows", "captured", "truncated"),
    [
        ([{"test_case_ordinal": 7, "attempt_number": 1, "transcript": {"lines": [], "truncated": True}}], True, True),
        ([{"test_case_ordinal": 7, "attempt_number": 1, "transcript": None}], False, False),
        (
            [
                {"test_case_ordinal": 7, "attempt_number": 1, "transcript": None},
                {"test_case_ordinal": 7, "attempt_number": 2, "transcript": {"lines": [], "truncated": False}},
            ],
            True,
            False,
        ),
    ],
)
def test_the_transcript_notice_reads_only_the_retained_rows(
    rows: list[dict[str, object]], captured: bool, truncated: bool
) -> None:
    notice = retained_transcript_notice(rows)

    assert notice is not None
    assert notice.ordinal == 7
    assert (notice.captured, notice.truncated) == (captured, truncated)
    assert notice.attempt_numbers == tuple(range(1, len(rows) + 1))


def test_no_retained_rows_means_no_notice() -> None:
    assert retained_transcript_notice([]) is None


# ── Queries ────────────────────────────────────────────────────────────────


async def _judgment(
    session: AsyncSession,
    contest: Contest,
    team: User,
    *,
    status: JudgmentStatus = JudgmentStatus.DONE,
    cases: int = 3,
) -> str:
    _submission_id, judgment_id = await make_interactive_contest_judgment(
        session, contest, team, status=status, cases=cases
    )
    return judgment_id


async def test_a_reaper_recovery_shows_both_dispatches_with_their_own_measures(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    judgment_id = await _judgment(session, running_contest, team_user)
    first = await insert_dispatch(
        session, owner_column=OWNER, owner_id=judgment_id, state="abandoned", end_reason="superseded", duration_s=None
    )
    await insert_cases(session, first, [(1, 1, Verdict.AC)])
    second = await insert_dispatch(
        session,
        owner_column=OWNER,
        owner_id=judgment_id,
        state="completed",
        end_reason="verdict",
        started_offset_s=100,
        queue_s=0.25,
        duration_s=98.5,
        queued_at_source="reaper_requeue",
        requeue_count=1,
        current=True,
    )
    await insert_cases(session, second, [(1, 1, Verdict.AC), (2, 1, Verdict.AC), (3, 1, Verdict.AC)])
    await session.commit()

    diagnostics = await build_judgment_diagnostics(session, domain="contest", judgment_id=judgment_id)

    assert diagnostics is not None
    assert not diagnostics.legacy and not diagnostics.provisional
    assert diagnostics.total_cases == 3
    assert diagnostics.max_wall_time_ms == 1488
    assert diagnostics.total_seconds == pytest.approx(201.0)
    latest, earlier = diagnostics.dispatches
    assert diagnostics.current is latest and not diagnostics.current_unrecorded
    assert (latest.id, latest.number, latest.is_current) == (second, 2, True)
    assert latest.queue_seconds == pytest.approx(0.25)
    assert latest.duration_seconds == pytest.approx(98.5)
    assert latest.queued_at_source == "reaper_requeue"
    assert latest.progress.completed == 3
    assert (earlier.id, earlier.state, earlier.is_current) == (first, "abandoned", False)
    assert earlier.duration_seconds is None
    assert earlier.finished_at is None
    assert earlier.progress.completed == 1


async def test_a_running_judgment_reports_provisional_elapsed_time(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    judgment_id = await _judgment(session, running_contest, team_user, status=JudgmentStatus.JUDGING)
    await insert_dispatch(
        session, owner_column=OWNER, owner_id=judgment_id, state="active", duration_s=None, current=True
    )
    await session.commit()

    diagnostics = await build_judgment_diagnostics(
        session, domain="contest", judgment_id=judgment_id, now=BASE_TIME + timedelta(seconds=30)
    )

    assert diagnostics is not None and diagnostics.provisional
    assert diagnostics.total_seconds is None
    assert diagnostics.total_elapsed_seconds == pytest.approx(31.0)
    assert diagnostics.current is not None
    assert diagnostics.current.elapsed_seconds == pytest.approx(30.0)
    assert diagnostics.current.duration_seconds is None


async def test_a_judgment_without_history_is_legacy_and_estimates_nothing(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    judgment_id = await _judgment(session, running_contest, team_user)

    diagnostics = await build_judgment_diagnostics(session, domain="contest", judgment_id=judgment_id)

    assert diagnostics is not None and diagnostics.legacy
    assert diagnostics.dispatches == ()
    assert diagnostics.current is None
    assert diagnostics.last_execution_seconds == pytest.approx(100.0)


async def test_the_notice_survives_a_successor_dispatch_that_recorded_nothing_yet(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    judgment_id = await _judgment(session, running_contest, team_user, status=JudgmentStatus.JUDGING)
    first = await insert_dispatch(
        session, owner_column=OWNER, owner_id=judgment_id, state="abandoned", end_reason="superseded", duration_s=None
    )
    await insert_cases(session, first, [(1, 1, Verdict.AC), (2, 1, Verdict.AC)])
    await insert_dispatch(
        session,
        owner_column=OWNER,
        owner_id=judgment_id,
        state="active",
        started_offset_s=50,
        duration_s=None,
        current=True,
    )
    await session.execute(
        submission_interactive_attempts.insert().values(
            judgment_id=judgment_id,
            attempt_number=1,
            test_case_ordinal=2,
            transcript={"lines": [], "truncated": True},
        )
    )
    await session.commit()

    diagnostics = await build_judgment_diagnostics(session, domain="contest", judgment_id=judgment_id)

    assert diagnostics is not None and diagnostics.transcript is not None
    assert (diagnostics.transcript.ordinal, diagnostics.transcript.truncated) == (2, True)
    assert diagnostics.current is not None and diagnostics.current.progress.completed == 0


async def test_cases_are_paged_and_clamped_and_scoped_to_their_judgment(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    judgment_id = await _judgment(session, running_contest, team_user, cases=120)
    dispatch_id = await insert_dispatch(
        session, owner_column=OWNER, owner_id=judgment_id, state="completed", end_reason="verdict"
    )
    await insert_cases(session, dispatch_id, [(ordinal, 1, Verdict.AC) for ordinal in range(1, 121)])
    await session.commit()

    third = await load_dispatch_cases(session, dispatch_id=dispatch_id, page=3)
    beyond = await load_dispatch_cases(session, dispatch_id=dispatch_id, page=99)

    assert (third.page, third.pages, third.total, len(third.items)) == (3, 3, 120, 20)
    assert third.items[0]["test_case_ordinal"] == 101
    assert third.items[0]["started_at"].tzinfo is not None
    assert "transcript" not in third.items[0]
    assert beyond.page == 3
    assert await dispatch_belongs_to_judgment(
        session, domain="contest", dispatch_id=dispatch_id, judgment_id=judgment_id
    )
    assert not await dispatch_belongs_to_judgment(
        session, domain="contest", dispatch_id=dispatch_id, judgment_id="00000000-0000-0000-0000-000000000000"
    )
    assert not await dispatch_belongs_to_judgment(
        session, domain="arena", dispatch_id=dispatch_id, judgment_id=judgment_id
    )


@pytest.mark.parametrize("status", [JudgmentStatus.FAILED, JudgmentStatus.JUDGING])
async def test_a_successor_without_history_is_not_credited_to_the_older_dispatch(
    session: AsyncSession, running_contest: Contest, team_user: User, status: JudgmentStatus
) -> None:
    """A dies with its row active; B holds the claim but never reached the interactive flow (#340 review F1)."""
    judgment_id = await _judgment(session, running_contest, team_user, status=status)
    older = await insert_dispatch(session, owner_column=OWNER, owner_id=judgment_id, state="active", duration_s=None)
    await insert_cases(session, older, [(1, 1, Verdict.AC)])
    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.id == judgment_id)
        .values(attempt_token="worker-test:successor-b")
    )
    await session.commit()

    diagnostics = await build_judgment_diagnostics(
        session, domain="contest", judgment_id=judgment_id, now=BASE_TIME + timedelta(seconds=500)
    )

    assert diagnostics is not None
    assert diagnostics.current is None and diagnostics.current_unrecorded
    [dispatch] = diagnostics.dispatches
    assert not dispatch.is_current and not dispatch.is_active
    assert dispatch.lost_claim_unrecorded
    assert dispatch.elapsed_seconds is None
    assert dispatch.duration_seconds is None
    assert "may have been running" in dispatch.progress.note


# ── Standard judge (#347) ──────────────────────────────────────────────────


def test_an_internal_error_settles_the_case_and_stops_the_dispatch() -> None:
    progress = dispatch_progress(
        [(1, 1, Verdict.AC, None), (2, 1, None, "internal_error")], state="interrupted", total_cases=5
    )
    assert (progress.completed, progress.retry_pending, progress.stopped) == (2, 0, True)
    assert progress.note == "Stopped at case 2: internal judge error."


def test_a_recoverable_sandbox_failure_awaits_its_retry() -> None:
    progress = dispatch_progress([(1, 1, None, "isolate_runtime")], state="active", total_cases=5)
    assert (progress.completed, progress.retry_pending) == (0, 1)
    assert progress.note == "Case 1 failed its first attempt; its retry is pending."


def test_a_failed_retry_after_a_sandbox_failure_is_decisive() -> None:
    progress = dispatch_progress(
        [(1, 1, None, "isolate_runtime"), (1, 2, None, "internal_error")], state="interrupted", total_cases=5
    )
    assert (progress.completed, progress.retry_pending, progress.stopped) == (1, 0, True)
    assert progress.note == "Stopped at case 1: internal judge error."


async def test_a_standard_judgment_reads_as_standard_with_no_conversation(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    _submission, judgment_id = await make_interactive_contest_judgment(
        session, running_contest, team_user, validator_type=ProblemValidatorType.STANDARD
    )
    dispatch_id = await insert_dispatch(
        session,
        owner_column=OWNER,
        owner_id=judgment_id,
        state="completed",
        end_reason="verdict",
        current=True,
        judge_mode="standard",
    )
    await insert_cases(session, dispatch_id, [(1, 1, Verdict.AC), (2, 1, Verdict.AC)], standard=True)
    # Even a stray retained-attempt row is never announced for a standard judgment.
    await session.execute(
        submission_interactive_attempts.insert().values(
            id="stray", judgment_id=judgment_id, attempt_number=1, test_case_ordinal=1, created_at=BASE_TIME
        )
    )
    await session.commit()

    diagnostics = await build_judgment_diagnostics(session, domain="contest", judgment_id=judgment_id)
    cases = await load_dispatch_cases(session, dispatch_id=dispatch_id, page=1)

    assert diagnostics is not None
    assert not diagnostics.interactive and diagnostics.transcript is None
    [dispatch] = diagnostics.dispatches
    assert dispatch.judge_mode == "standard" and not dispatch.is_interactive
    assert {row["judge_mode"] for row in cases.items} == {"standard"}
    assert all(row["user_lines"] is None and row["repetitions_run"] == 3 for row in cases.items)
