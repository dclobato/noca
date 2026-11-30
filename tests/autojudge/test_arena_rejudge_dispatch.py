#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A rejudge judges what is published and active when it is dispatched (#14).

Each test queues a rejudge through Arena's own ``build_rejudge_jobs`` and drives
the real Arena worker job against the database. Changes committed before dispatch
-- new test cases, a newly activated validator or checker -- are what the job runs;
a change published while it runs never reaches it. The contestant run, the
checker attempt, the interactive replay and the compilers are scripted; the
snapshot read, the active-validator read and every database write are real.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from _autojudge_db_seeds import _make_arena_user
from _autojudge_worker_fakes import _make_language
from _testcase_edit_helpers import CaseSet, domain_case_root, publish_cases, write_case_files
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from arena.models.arena_problems import ArenaProblem, ArenaProblemCustomValidator, ArenaTestCase
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from arena.services.rejudge_service import build_rejudge_jobs
from autojudge import arena_submission_job, checker_case, custom_validator_submission
from autojudge.checker_runner import CheckerAttemptResult
from autojudge.checker_verdict import CheckerClassification, CheckerOutcomeKind
from autojudge.db import open_db
from autojudge.types import CompileResult, RepetitionCaseResult
from shared.db_schema.arena import arena_problem_custom_validators, arena_problems
from shared.enumerations import CustomValidatorActiveState, JudgmentStatus, ProblemValidatorType, Verdict
from shared.language_registry import default_language_registry

pytestmark = pytest.mark.asyncio

_REGISTRY = default_language_registry()
_EXECUTOR = ThreadPoolExecutor(max_workers=2)
V1: CaseSet = {1: (b"v1 in 1\n", b"v1 ref 1\n"), 2: (b"v1 in 2\n", b"v1 ref 2\n")}
V2: CaseSet = {1: (b"v2 in 1\n", b"v2 ref 1\n"), 2: (b"v2 in 2\n", b"v2 ref 2\n")}
V3: CaseSet = {1: (b"v3 in 1\n", b"v3 ref 1\n"), 2: (b"v3 in 2\n", b"v3 ref 2\n")}
STRATEGIES = [ProblemValidatorType.INTERACTIVE, ProblemValidatorType.OUTPUT_CHECKER]


def _for(strategy: ProblemValidatorType, cases: CaseSet) -> CaseSet:
    """Interactive cases carry no reference output."""
    if strategy is ProblemValidatorType.INTERACTIVE:
        return {ordinal: (data, None) for ordinal, (data, _reference) in cases.items()}
    return cases


async def _seed(session: AsyncSession, strategy: ProblemValidatorType) -> tuple[str, str]:
    """A problem on V1 with active source ``SOURCE-A`` and one settled judgment; return (problem, rejudge)."""
    language = _make_language(session)
    user = _make_arena_user(session)
    await session.flush()
    problem = ArenaProblem(
        arena_number=1,
        title="Rejudge dispatch",
        owner_id=user.id,
        problem_statement="<p>x</p>",
        validator_type=strategy,
    )
    session.add(problem)
    await session.flush()
    checker = strategy is ProblemValidatorType.OUTPUT_CHECKER
    session.add_all(
        [
            ArenaTestCase(
                problem_id=problem.id,
                ordinal=ordinal,
                input_size_bytes=len(data),
                reference_size_bytes=len(reference) if checker else None,
            )
            for ordinal, (data, reference) in V1.items()
        ]
    )
    session.add(
        ArenaProblemCustomValidator(
            validator_type=strategy,
            problem_id=problem.id,
            active_language_id=language.id,
            active_source="SOURCE-A",
            active_state=CustomValidatorActiveState.VALID,
            active_validated_at=datetime.now(UTC),
        )
    )
    submission = ArenaSubmission(
        user_id=user.id,
        problem_id=problem.id,
        language_id=language.id,
        source_code="print(input())",
        source_hash="a" * 64,
        source_size_bytes=14,
    )
    session.add(submission)
    await session.flush()
    session.add(
        ArenaSubmissionJudgment(
            submission_id=submission.id, status=JudgmentStatus.DONE.value, final_verdict=Verdict.WA.value
        )
    )
    await session.commit()
    write_case_files(domain_case_root("arena") / problem.id, _for(strategy, V1), checker=checker)

    result = await build_rejudge_jobs(session, problem.id)
    await session.commit()
    assert len(result.jobs) == 1
    return problem.id, result.jobs[0].judgment_id


class _Script:
    """Scripts compilers, runs and validator attempts; records what the job was given."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        engine: AsyncEngine,
        problem_id: str,
        strategy: ProblemValidatorType,
        *,
        publish_while_compiling: CaseSet | None = None,
    ) -> None:
        self.validator_sources: list[str] = []
        self.inputs: list[bytes] = []
        self.references: list[bytes | None] = []

        async def compile_contestant(*args: Any, **kwargs: Any) -> CompileResult:
            if publish_while_compiling is not None:
                await publish_cases(
                    engine,
                    "arena",
                    problem_id,
                    _for(strategy, publish_while_compiling),
                    checker=strategy is ProblemValidatorType.OUTPUT_CHECKER,
                )
            return CompileResult(success=True, exit_code=0, compile_log="", artifact_data=b"bin")

        async def compile_validator(source: Any, *args: Any, **kwargs: Any) -> CompileResult:
            self.validator_sources.append(source.source_code)
            return CompileResult(success=True, exit_code=0, compile_log="", artifact_data=b"validator")

        async def run(**kwargs: Any) -> RepetitionCaseResult:
            self.inputs.append(kwargs["input_data"])
            return RepetitionCaseResult(
                verdict=Verdict.AC,
                total_wall_time_ms=5,
                peak_memory_kb=64,
                peak_output_bytes=4,
                peak_pids=1,
                exit_code=0,
                exit_signal=None,
                stdout_excerpt=b"out\n",
                stderr_excerpt=b"",
                runs=1,
                captured_stdout=b"out\n",
            )

        async def check(**kwargs: Any) -> CheckerAttemptResult:
            self.references.append(kwargs["case"].reference_output)
            return CheckerAttemptResult(
                CheckerClassification(CheckerOutcomeKind.VERDICT, verdict=Verdict.AC), exit_code=0
            )

        async def replay(**kwargs: Any) -> tuple[Any, None]:
            # The real function returns no result for a checker problem, which runs case by case.
            if strategy is ProblemValidatorType.OUTPUT_CHECKER:
                return None, None
            self.inputs.extend(data for _ordinal, data in kwargs["test_cases"])
            result = SimpleNamespace(
                classification=SimpleNamespace(verdict=Verdict.AC),
                wall_time_ms=3,
                memory_kb=8,
                contestant_output_bytes=4,
            )
            return result, None

        monkeypatch.setattr(arena_submission_job, "compile_submission", compile_contestant)
        monkeypatch.setattr(custom_validator_submission, "compile_submission", compile_validator)
        monkeypatch.setattr(arena_submission_job, "_run_repeated_test_case", run)
        monkeypatch.setattr(arena_submission_job, "run_custom_validator_submission", replay)
        monkeypatch.setattr(checker_case, "run_checker_attempt", check)
        monkeypatch.setattr(checker_case, "_put_bytes", lambda container, data, path: None)


async def _dispatch(engine: AsyncEngine, session: AsyncSession, judgment_id: str) -> ArenaSubmissionJudgment:
    await session.close()
    pool = AsyncMock()
    pool.acquire = AsyncMock(side_effect=lambda language_id: f"{language_id}-container")
    pool.release = AsyncMock()
    valkey = AsyncMock()
    valkey.pipeline = Mock(return_value=Mock(execute=AsyncMock()))
    async with open_db(engine) as db:
        queued = await db.get_arena_submission_for_judging(judgment_id)
        await arena_submission_job.process_arena_submission_job(
            submission=queued,
            db=db,
            valkey=valkey,
            pool_manager=pool,
            language_registry=_REGISTRY,
            docker_client=Mock(),
            executor=_EXECUTOR,
            worker_id="worker-1",
            attempt_token="worker-1:attempt",
        )
    async with AsyncSession(engine) as reader:
        judgment = await reader.get(ArenaSubmissionJudgment, judgment_id)
        assert judgment is not None
        return judgment


async def _generation(engine: AsyncEngine, problem_id: str) -> int:
    async with AsyncSession(engine) as reader:
        value = await reader.scalar(
            select(arena_problems.c.artifact_generation).where(arena_problems.c.id == problem_id)
        )
    return int(value or 0)


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_changes_committed_before_dispatch_are_what_the_rejudge_runs(
    engine: AsyncEngine, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, strategy: ProblemValidatorType
) -> None:
    problem_id, judgment_id = await _seed(session, strategy)
    # Between queueing and dispatch: new cases are published and a new revision activated.
    await publish_cases(
        engine, "arena", problem_id, _for(strategy, V2), checker=strategy is ProblemValidatorType.OUTPUT_CHECKER
    )
    await session.execute(
        update(arena_problem_custom_validators)
        .where(arena_problem_custom_validators.c.problem_id == problem_id)
        .values(active_source="SOURCE-B")
    )
    await session.commit()
    published = await _generation(engine, problem_id)
    script = _Script(monkeypatch, engine, problem_id, strategy)

    judgment = await _dispatch(engine, session, judgment_id)

    assert (judgment.status, judgment.autojudge_verdict) == (JudgmentStatus.DONE.value, Verdict.AC.value)
    assert script.validator_sources == ["SOURCE-B"]
    assert script.inputs == [data for data, _reference in V2.values()]
    if strategy is ProblemValidatorType.OUTPUT_CHECKER:
        assert script.references == [reference for _data, reference in V2.values()]
    assert judgment.test_data_generation == published


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_a_change_published_while_the_rejudge_runs_never_reaches_it(
    engine: AsyncEngine, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, strategy: ProblemValidatorType
) -> None:
    problem_id, judgment_id = await _seed(session, strategy)
    dispatched = await _generation(engine, problem_id)
    script = _Script(monkeypatch, engine, problem_id, strategy, publish_while_compiling=V3)

    judgment = await _dispatch(engine, session, judgment_id)

    assert judgment.status == JudgmentStatus.DONE.value
    assert script.validator_sources == ["SOURCE-A"]
    assert script.inputs == [data for data, _reference in V1.values()]
    if strategy is ProblemValidatorType.OUTPUT_CHECKER:
        assert script.references == [reference for _data, reference in V1.values()]
    # The judgment records the publication it ran, which the later edit has moved past.
    assert judgment.test_data_generation == dispatched < await _generation(engine, problem_id)
