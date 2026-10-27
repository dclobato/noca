#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Seed rows of the interactive diagnostics history for the #340 view tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import (
    arena_submission_judgments,
    judge_case_attempts,
    judge_dispatches,
    submission_judgments,
)
from shared.enumerations import JudgmentStatus, ProblemValidatorType, Verdict
from web.models.contest import Contest
from web.models.language import Language
from web.models.problem import Problem, ProblemTestCase
from web.models.submission import Submission, SubmissionJudgment
from web.models.users import User

BASE_TIME = datetime(2026, 10, 26, 4, 6, 20, tzinfo=UTC)
_OWNER_TABLES = {
    "submission_judgment_id": submission_judgments,
    "arena_judgment_id": arena_submission_judgments,
}


async def insert_dispatch(
    session: AsyncSession,
    *,
    owner_column: str,
    owner_id: str,
    state: str,
    started_offset_s: float = 0.0,
    queue_s: float = 0.5,
    duration_s: float | None = 10.0,
    end_reason: str | None = None,
    queued_at_source: str = "created",
    requeue_count: int = 0,
    worker_id: str = "worker-test",
    current: bool = False,
    judge_mode: str = "interactive",
) -> str:
    """Insert one dispatch starting ``started_offset_s`` after :data:`BASE_TIME`.

    With ``current``, the owner judgment's claim is set to this dispatch's token,
    as the worker's dispatch does, so the view treats it as the current attempt.

    Returns:
        The dispatch id.
    """
    dispatch_id = str(uuid.uuid4())
    attempt_token = f"{worker_id}:{dispatch_id[:24]}"
    dispatched_at = BASE_TIME + timedelta(seconds=started_offset_s)
    await session.execute(
        judge_dispatches.insert().values(
            id=dispatch_id,
            judge_mode=judge_mode,
            attempt_token=attempt_token,
            worker_id=worker_id,
            requeue_count=requeue_count,
            queued_at=dispatched_at - timedelta(seconds=queue_s),
            queued_at_source=queued_at_source,
            dispatched_at=dispatched_at,
            cases_started_at=dispatched_at + timedelta(seconds=1),
            finished_at=None if duration_s is None else dispatched_at + timedelta(seconds=duration_s),
            state=state,
            end_reason=end_reason,
            **{owner_column: owner_id},
        )
    )
    if current:
        owner = _OWNER_TABLES[owner_column]
        await session.execute(update(owner).where(owner.c.id == owner_id).values(attempt_token=attempt_token))
    return dispatch_id


async def insert_cases(
    session: AsyncSession,
    dispatch_id: str,
    cases: list[tuple[int, int, Verdict | None]],
    *,
    crash_reason: str | None = None,
    standard: bool = False,
    failure_reason: str | None = None,
) -> None:
    """Insert ``(ordinal, attempt_number, verdict)`` case rows for a dispatch.

    ``standard`` writes standard-judge rows: no phases or bridge counters, a
    repetition count instead, and ``failure_reason`` on rows without a verdict.
    """
    for index, (ordinal, attempt_number, verdict) in enumerate(cases):
        started = BASE_TIME + timedelta(seconds=2 + index)
        if standard:
            await session.execute(
                judge_case_attempts.insert().values(
                    dispatch_id=dispatch_id,
                    test_case_ordinal=ordinal,
                    attempt_number=attempt_number,
                    started_at=started,
                    finished_at=started + timedelta(milliseconds=300),
                    duration_ms=300,
                    wall_time_ms=None if verdict is None else 200 + ordinal,
                    memory_kb=None if verdict is None else 1024,
                    repetitions_run=None if verdict is None else 3,
                    verdict=verdict,
                    failure_reason=failure_reason if verdict is None else None,
                )
            )
            continue
        await session.execute(
            judge_case_attempts.insert().values(
                dispatch_id=dispatch_id,
                test_case_ordinal=ordinal,
                attempt_number=attempt_number,
                started_at=started,
                finished_at=started + timedelta(milliseconds=700),
                duration_ms=700,
                acquire_ms=0,
                setup_ms=40,
                conversation_ms=600,
                finalize_ms=10,
                wall_time_ms=None if verdict is None else 500 + ordinal,
                memory_kb=None if verdict is None else 2048,
                verdict=verdict,
                crash_reason=crash_reason if verdict is None else None,
                user_lines=2500,
                validator_lines=2500,
                user_bytes=17000,
                validator_bytes=5000,
            )
        )


async def make_interactive_contest_judgment(
    session: AsyncSession,
    contest: Contest,
    team: User,
    *,
    status: JudgmentStatus = JudgmentStatus.DONE,
    final_verdict: Verdict | None = Verdict.AC,
    cases: int = 3,
    validator_type: ProblemValidatorType = ProblemValidatorType.INTERACTIVE,
) -> tuple[str, str]:
    """Create a problem (interactive by default), its test cases, a submission, and one judgment.

    Returns:
        ``(submission_id, judgment_id)``.
    """
    ordinal = (
        int(
            await session.scalar(
                select(func.coalesce(func.max(Problem.ordinal), 0)).where(Problem.contest_id == contest.id)
            )
            or 0
        )
        + 1
    )
    problem = Problem(
        contest_id=contest.id,
        title=f"Interactive {ordinal}",
        ordinal=ordinal,
        color="#00aa00",
        validator_type=validator_type,
    )
    session.add(problem)
    if await session.get(Language, "python3") is None:
        session.add(
            Language(
                id="python3",
                name="Python",
                icon="python",
                compile_image="c",
                run_image="r",
                compile_cmd=["true"],
                run_cmd=["true"],
                source_filename="main.py",
                artifact_path="/sandbox/main.py",
                artifact_is_source=True,
                compile_timeout_s=10.0,
                active=True,
            )
        )
    await session.flush()
    for case_ordinal in range(1, cases + 1):
        session.add(ProblemTestCase(problem_id=problem.id, ordinal=case_ordinal))
    submission = Submission(
        problem_id=problem.id,
        team_id=team.id,
        language_id="python3",
        source_code="print(1)",
        source_hash="0" * 64,
        source_size_bytes=8,
    )
    session.add(submission)
    await session.flush()
    terminal = status in (JudgmentStatus.DONE, JudgmentStatus.FAILED)
    judgment = SubmissionJudgment(
        submission_id=submission.id,
        status=status,
        autojudge_verdict=final_verdict,
        final_verdict=final_verdict,
        max_wall_time_ms=1488,
        created_at=BASE_TIME - timedelta(seconds=1),
        started_at=BASE_TIME + timedelta(seconds=100),
        finished_at=BASE_TIME + timedelta(seconds=200) if terminal else None,
    )
    session.add(judgment)
    await session.commit()
    return str(submission.id), str(judgment.id)
