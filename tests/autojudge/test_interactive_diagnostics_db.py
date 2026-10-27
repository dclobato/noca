#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Diagnostics history of interactive judgments against the real accessors (#339)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import cycle
from typing import Any
from unittest.mock import AsyncMock

import pytest
from _autojudge_db_seeds import TEST_ATTEMPT_TOKEN, _make_judgment, _make_language, _make_submission
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_custom_validator_submission import _result, _run

from autojudge import custom_validator_submission as service
from autojudge.db import open_db
from autojudge.interactive_metrics import CaseAttemptTiming, InteractivePhaseTimings, InteractiveTraffic
from autojudge.types import JudgmentOwnershipLost, QueueEntry
from shared.db_schema import judge_case_attempts, judge_dispatches, submission_interactive_attempts
from shared.enumerations import (
    CustomValidatorCrashReason,
    DispatchEndReason,
    DispatchState,
    JudgmentStatus,
    QueueEntrySource,
    Verdict,
)
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.users import User

pytestmark = pytest.mark.asyncio

OTHER_TOKEN = "worker-test:attempt-2"


def _naive(value: datetime) -> datetime:
    """Compare timestamps the same way on SQLite and PostgreSQL."""
    return value.replace(tzinfo=None)


async def _judgment(session: AsyncSession, problem: Problem, team: User) -> str:
    language = _make_language(session)
    await session.flush()
    submission = _make_submission(session, problem, team, language)
    await session.flush()
    judgment = _make_judgment(session, submission, status=JudgmentStatus.QUEUED, attempt_token=None)
    await session.commit()
    return str(judgment.id)


async def _dispatches(session: AsyncSession, judgment_id: str) -> list[Any]:
    rows = await session.execute(
        select(judge_dispatches)
        .where(judge_dispatches.c.submission_judgment_id == judgment_id)
        .order_by(judge_dispatches.c.cases_started_at)
    )
    return list(rows.mappings().all())


async def _cases(session: AsyncSession, dispatch_id: str) -> list[Any]:
    rows = await session.execute(
        select(judge_case_attempts)
        .where(judge_case_attempts.c.dispatch_id == dispatch_id)
        .order_by(judge_case_attempts.c.test_case_ordinal, judge_case_attempts.c.attempt_number)
    )
    return list(rows.mappings().all())


def _timing(dispatch_id: str) -> CaseAttemptTiming:
    now = datetime.now(UTC)
    return CaseAttemptTiming(dispatch_id, now - timedelta(seconds=2), now, 2000, 15)


def _measured(verdict: Verdict | None, **kwargs: Any) -> service.InteractiveAttemptResult:
    """Return an attempt result that carries bridge counters and phase timings."""
    from dataclasses import replace

    return replace(
        _result(verdict, **kwargs),
        traffic=InteractiveTraffic(user_lines=2500, validator_lines=2500, user_bytes=17_000, validator_bytes=5000),
        phases=InteractivePhaseTimings(setup_ms=40, conversation_ms=1200, finalize_ms=10),
        wall_time_ms=1100,
    )


async def test_open_records_the_claim_and_the_creation_queue_time(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-1", TEST_ATTEMPT_TOKEN)
        dispatch_id = await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
        )

    [row] = await _dispatches(session, judgment_id)
    assert row["id"] == dispatch_id
    assert row["worker_id"] == "worker-1"
    assert row["state"] == DispatchState.ACTIVE
    assert row["queued_at_source"] == QueueEntrySource.CREATED
    assert row["requeue_count"] == 0
    assert row["finished_at"] is None
    assert row["queued_at"] <= row["dispatched_at"]
    # Opening happens at claim time; the case loop has not started yet.
    assert row["cases_started_at"] is None
    assert row["judge_mode"] == "standard"  # the fixture problem is not interactive


async def test_a_requeued_dispatch_abandons_the_previous_one_without_inventing_its_end(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    requeued_at = datetime.now(UTC)
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-1", TEST_ATTEMPT_TOKEN)
        first = await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
        )
        await db.set_judgment_dispatched(judgment_id, "worker-1", OTHER_TOKEN)
        second = await db.open_judge_dispatch(
            domain="contest",
            owner_id=judgment_id,
            attempt_token=OTHER_TOKEN,
            queue_entry=QueueEntry(requeued_at=requeued_at, requeue_count=1),
        )

    old, new = await _dispatches(session, judgment_id)
    assert (old["id"], new["id"]) == (first, second)
    assert old["state"] == DispatchState.ABANDONED
    assert old["end_reason"] == DispatchEndReason.SUPERSEDED
    assert old["finished_at"] is None
    assert new["state"] == DispatchState.ACTIVE
    assert new["queued_at_source"] == QueueEntrySource.REAPER_REQUEUE
    assert _naive(new["queued_at"]) == _naive(requeued_at)
    assert new["requeue_count"] == 1

    # The old attempt noticing its loss later records when it really stopped.
    async with open_db(engine) as db:
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "ownership_lost")
    old, _ = await _dispatches(session, judgment_id)
    assert old["state"] == DispatchState.ABANDONED
    assert old["end_reason"] == DispatchEndReason.SUPERSEDED
    assert old["finished_at"] is not None


async def test_an_attempt_that_lost_the_claim_opens_no_dispatch(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-1", OTHER_TOKEN)
        with pytest.raises(JudgmentOwnershipLost):
            await db.open_judge_dispatch(
                domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
            )

    assert await _dispatches(session, judgment_id) == []


async def test_case_metrics_survive_the_transcript_of_later_cases(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-1", TEST_ATTEMPT_TOKEN)
        dispatch_id = await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
        )
        for ordinal in (1, 2, 3):
            await db.insert_interactive_attempt(
                domain="contest",
                owner_id=judgment_id,
                attempt_number=1,
                test_case_ordinal=ordinal,
                result=_measured(Verdict.AC),
                attempt_token=TEST_ATTEMPT_TOKEN,
                case_timing=_timing(dispatch_id),
            )

    cases = await _cases(session, dispatch_id)
    assert [case["test_case_ordinal"] for case in cases] == [1, 2, 3]
    assert cases[0]["duration_ms"] == 2000
    assert cases[0]["acquire_ms"] == 15
    assert cases[0]["conversation_ms"] == 1200
    assert cases[0]["wall_time_ms"] == 1100
    assert cases[0]["user_lines"] == 2500
    assert cases[0]["validator_bytes"] == 5000
    transcripts = (
        (
            await session.execute(
                select(submission_interactive_attempts.c.test_case_ordinal).where(
                    submission_interactive_attempts.c.judgment_id == judgment_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert transcripts == [3]


async def test_a_superseded_attempt_cannot_add_cases_to_its_successor(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-1", TEST_ATTEMPT_TOKEN)
        first = await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
        )
        await db.set_judgment_dispatched(judgment_id, "worker-1", OTHER_TOKEN)
        second = await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=OTHER_TOKEN, queue_entry=QueueEntry()
        )
        with pytest.raises(JudgmentOwnershipLost):
            await db.insert_interactive_attempt(
                domain="contest",
                owner_id=judgment_id,
                attempt_number=1,
                test_case_ordinal=1,
                result=_measured(Verdict.AC),
                attempt_token=TEST_ATTEMPT_TOKEN,
                case_timing=_timing(first),
            )

    assert await _cases(session, first) == []
    assert await _cases(session, second) == []


async def _judge(
    engine,
    judgment_id: str,
    outcomes: list[service.InteractiveAttemptResult],
    monkeypatch: pytest.MonkeyPatch,
    *,
    on_progress: Any = None,
) -> service.InteractiveAttemptResult | None:
    """Replay the real interactive loop over ``len(outcomes)`` cases with a real database.

    The loop leaves its dispatch open; ``dispatch_job`` closes it after the
    owner's terminal write, which these tests do explicitly.
    """
    monkeypatch.setattr(service, "run_docker_interaction", AsyncMock(side_effect=outcomes))
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = cycle(["contestant", "validator"])
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-1", TEST_ATTEMPT_TOKEN)
        # The pipeline opens the dispatch when it claims the judgment, before
        # handing it to the interactive loop.
        dispatch_id = await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
        )
        result, _ = await _run(
            pool=pool,
            db=db,
            test_cases=[(ordinal, b"input") for ordinal in range(1, len(outcomes) + 1)],
            on_progress=on_progress,
            judgment_id=judgment_id,
            attempt_token=TEST_ATTEMPT_TOKEN,
            dispatch_id=dispatch_id,
        )
    return result


async def test_an_accepted_judgment_keeps_metrics_for_every_case(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    result = await _judge(engine, judgment_id, [_measured(Verdict.AC) for _ in range(5)], monkeypatch)

    assert result is not None and result.classification.verdict == Verdict.AC
    [dispatch] = await _dispatches(session, judgment_id)
    # Nothing claims completion before the verdict is persisted.
    assert dispatch["state"] == DispatchState.ACTIVE
    assert dispatch["finished_at"] is None
    async with open_db(engine) as db:
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "finished")
    [dispatch] = await _dispatches(session, judgment_id)
    assert dispatch["state"] == DispatchState.COMPLETED
    assert dispatch["end_reason"] == DispatchEndReason.VERDICT
    assert dispatch["finished_at"] is not None
    cases = await _cases(session, dispatch["id"])
    assert [case["test_case_ordinal"] for case in cases] == [1, 2, 3, 4, 5]
    assert all(case["conversation_ms"] == 1200 for case in cases)


async def test_a_failing_case_keeps_the_metrics_of_the_cases_before_it(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    outcomes = [_measured(Verdict.AC), _measured(Verdict.AC), _measured(Verdict.WA), _measured(Verdict.AC)]
    result = await _judge(engine, judgment_id, outcomes, monkeypatch)

    assert result is not None and result.classification.verdict == Verdict.WA
    [dispatch] = await _dispatches(session, judgment_id)
    cases = await _cases(session, dispatch["id"])
    assert [(case["test_case_ordinal"], case["verdict"]) for case in cases] == [
        (1, Verdict.AC),
        (2, Verdict.AC),
        (3, Verdict.WA),
    ]


async def test_a_validator_crash_records_both_attempts_of_the_case(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    crash = _measured(None, retryable=True, crash=CustomValidatorCrashReason.SIGNAL)
    await _judge(engine, judgment_id, [crash, crash], monkeypatch)

    [dispatch] = await _dispatches(session, judgment_id)
    assert dispatch["state"] == DispatchState.ACTIVE
    assert dispatch["end_reason"] == DispatchEndReason.VALIDATOR_FAILURE
    # The job then persists FAILED and returns normally.
    async with open_db(engine) as db:
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "finished")
    [dispatch] = await _dispatches(session, judgment_id)
    assert dispatch["state"] == DispatchState.INTERRUPTED
    assert dispatch["end_reason"] == DispatchEndReason.VALIDATOR_FAILURE
    cases = await _cases(session, dispatch["id"])
    assert [(case["test_case_ordinal"], case["attempt_number"]) for case in cases] == [(1, 1), (1, 2)]
    assert {case["crash_reason"] for case in cases} == {CustomValidatorCrashReason.SIGNAL}


async def test_losing_the_queue_lease_keeps_the_cases_already_run(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    renewals = 0

    async def on_progress() -> None:
        nonlocal renewals
        renewals += 1
        # Renewals happen before and after each case attempt; the third is the
        # one before case 2.
        if renewals == 3:
            raise JudgmentOwnershipLost("reaped")

    with pytest.raises(JudgmentOwnershipLost):
        await _judge(engine, judgment_id, [_measured(Verdict.AC)] * 3, monkeypatch, on_progress=on_progress)
    async with open_db(engine) as db:
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "ownership_lost")

    [dispatch] = await _dispatches(session, judgment_id)
    assert dispatch["state"] == DispatchState.INTERRUPTED
    assert dispatch["end_reason"] == DispatchEndReason.OWNERSHIP_LOST
    assert [case["test_case_ordinal"] for case in await _cases(session, dispatch["id"])] == [1]


async def test_a_judgment_without_a_claim_records_no_history(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers without a claim (legacy paths, tests) leave the history untouched."""
    judgment_id = await _judgment(session, contest_problem, team_user)
    monkeypatch.setattr(service, "run_docker_interaction", AsyncMock(return_value=_measured(Verdict.AC)))
    monkeypatch.setattr(service, "prepare_interactive_containers", AsyncMock())
    pool = AsyncMock()
    pool.acquire.side_effect = cycle(["contestant", "validator"])
    async with open_db(engine) as db:
        await _run(pool=pool, db=db, judgment_id=judgment_id)

    assert await _dispatches(session, judgment_id) == []


async def test_a_terminal_write_that_fails_never_reads_as_completed(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verdict loop finished, but persisting the verdict raised (#339 review)."""
    judgment_id = await _judgment(session, contest_problem, team_user)
    await _judge(engine, judgment_id, [_measured(Verdict.AC)], monkeypatch)
    async with open_db(engine) as db:
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "error")

    [dispatch] = await _dispatches(session, judgment_id)
    assert dispatch["state"] == DispatchState.INTERRUPTED
    assert dispatch["end_reason"] == DispatchEndReason.ERROR
