#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Every job judges the test cases published when it was dispatched.

Each test publishes one edit while the job compiles and another after its first
case runs, through the editor's real swap, and checks that every case still saw
the dispatch-time bytes. The deletion variants remove a case the job has not run
yet: the job finishes from its snapshot, and the deleted case's result row follows
its foreign key's ``ON DELETE`` rule.
"""

from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from _autojudge_db_seeds import _make_arena_user
from _autojudge_worker_fakes import _FakeValkey, _make_language
from _testcase_edit_helpers import (
    CaseSet,
    domain_case_root,
    enforce_sqlite_foreign_keys,
    publish_cases,
    write_case_files,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from arena.models.arena_problems import ArenaProblem, ArenaTestCase
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from autojudge import arena_submission_job, profiling_job, profiling_steps, solution_test_job, submission_job
from autojudge.db import QueuedSubmission, open_db
from autojudge.runner import CompileResult
from autojudge.types import RepetitionCaseResult
from autojudge.worker import _process_job
from shared.db_schema import (
    arena_problems,
    arena_submission_judgments,
    arena_submission_test_results,
    problems,
    profiling_case_results,
    solution_test_case_results,
    solution_test_runs,
    submission_test_results,
)
from shared.enumerations import JudgmentStatus, ProblemValidatorType, ProfilingStatus, Verdict
from shared.language_registry import default_language_registry
from web.models import ProfilingRun
from web.models.problem import Problem
from web.models.submission import SubmissionJudgment

pytestmark = pytest.mark.asyncio

V1: CaseSet = {1: (b"v1 in 1\n", b"v1 out 1\n"), 2: (b"v1 in 2\n", b"v1 out 2\n")}
V2: CaseSet = {1: (b"v2 in 1\n", b"v2 out 1\n"), 2: (b"v2 in 2\n", b"v2 out 2\n")}
V3: CaseSet = {1: (b"v3 in 1\n", b"v3 out 1\n"), 2: (b"v3 in 2\n", b"v3 out 2\n")}
V1_SEEN = [(data, reference) for data, reference in V1.values()]
REGISTRY = default_language_registry()


def _result(verdict: Verdict = Verdict.AC) -> RepetitionCaseResult:
    return RepetitionCaseResult(
        verdict=verdict,
        total_wall_time_ms=5,
        peak_memory_kb=64,
        peak_output_bytes=2,
        peak_pids=1,
        exit_code=0,
        exit_signal=None,
        stdout_excerpt=b"",
        stderr_excerpt=b"",
    )


def _pool() -> AsyncMock:
    pool = AsyncMock()
    pool.acquire = AsyncMock(return_value="container-1")
    pool.release = AsyncMock()
    return pool


def _patch_job(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    engine: AsyncEngine,
    domain: str,
    problem_id: str,
    *,
    after_first: CaseSet = V3,
    deleted: tuple[int, ...] = (),
    verdicts: tuple[Verdict, ...] = (Verdict.AC, Verdict.AC),
) -> list[tuple[bytes, bytes]]:
    """Edit during compilation and after the first case; return each case's bytes."""
    seen: list[tuple[bytes, bytes]] = []

    async def compile_then_edit(*args: Any, **kwargs: Any) -> CompileResult:
        await publish_cases(engine, domain, problem_id, V2)  # type: ignore[arg-type]
        return CompileResult(success=True, exit_code=0, compile_log="", artifact_data=b"bin")

    async def run_then_edit(**kwargs: Any) -> RepetitionCaseResult:
        seen.append((kwargs["input_data"], kwargs["expected_output"]))
        if len(seen) == 1:
            await publish_cases(engine, domain, problem_id, after_first, deleted=deleted)  # type: ignore[arg-type]
        return _result(verdicts[len(seen) - 1])

    monkeypatch.setattr(module, "compile_submission", compile_then_edit)
    # Profiling runs its cases through a helper module of its own.
    runner_module = profiling_steps if module is profiling_job else module
    monkeypatch.setattr(runner_module, "_run_repeated_test_case", run_then_edit)
    return seen


# ---------------------------------------------------------------------------
# Contest submissions
# ---------------------------------------------------------------------------


def _queued(seed: dict[str, Any]) -> QueuedSubmission:
    submission = seed["submission"]
    return QueuedSubmission(
        judgment_id=seed["judgment"].id,
        submission_id=submission.id,
        contest_id=seed["contest"].id,
        contest_start_time=seed["contest"].start_time,
        problem_id=seed["problem"].id,
        team_id=submission.team_id,
        language_id=submission.language_id,
        source_code=submission.source_code,
        autojudge_only=True,
        accept_pe=False,
        stop_updating_scoreboard=120,
    )


async def _judge_contest(engine: AsyncEngine, session: AsyncSession, seed: dict[str, Any]) -> SubmissionJudgment:
    qs = _queued(seed)
    await session.close()
    async with open_db(engine) as db:
        await _process_job(
            submission=qs,
            db=db,
            valkey=_FakeValkey(),
            pool_manager=_pool(),
            language_registry=REGISTRY,
            docker_client=AsyncMock(),
            executor=None,
            worker_id="worker-1",
        )
    async with AsyncSession(engine) as reader:
        judgment = await reader.get(SubmissionJudgment, seed["judgment"].id)
        assert judgment is not None
        return judgment


async def test_contest_standard_job_judges_its_dispatch_snapshot(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id = seed_data["problem"].id
    write_case_files(domain_case_root("contest") / problem_id, V1)
    seen = _patch_job(monkeypatch, submission_job, engine, "contest", problem_id)
    generation_at_dispatch = seed_data["problem"].artifact_generation

    judgment = await _judge_contest(engine, session, seed_data)

    assert judgment.test_data_generation == generation_at_dispatch
    assert seen == V1_SEEN
    assert (judgment.status, judgment.autojudge_verdict) == (JudgmentStatus.DONE, Verdict.AC)
    assert (domain_case_root("contest") / problem_id / "001.in").read_bytes() == V3[1][0]


async def test_contest_job_finishes_when_an_unjudged_case_is_deleted(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id = seed_data["problem"].id
    case_ids = {case.ordinal: case.id for case in seed_data["test_cases"]}
    write_case_files(domain_case_root("contest") / problem_id, V1)
    await enforce_sqlite_foreign_keys(engine)
    seen = _patch_job(monkeypatch, submission_job, engine, "contest", problem_id, after_first={1: V3[1]}, deleted=(2,))

    judgment = await _judge_contest(engine, session, seed_data)

    assert seen == V1_SEEN
    assert (judgment.status, judgment.autojudge_verdict) == (JudgmentStatus.DONE, Verdict.AC)
    async with engine.connect() as conn:
        rows = (await conn.execute(select(submission_test_results.c.test_case_id))).scalars().all()
    assert set(rows) == {case_ids[1], None}, "the deleted case keeps its historical result"


async def test_contest_interactive_job_uses_its_dispatch_snapshot(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interactive runner receives the dispatch-time inputs, whatever is published later.

    The runner takes every case's input as one list when it starts, so this checks
    that list against an edit during compilation and one published while the
    (mocked) replay runs. It does not drive the real per-case interactive replay.
    """
    problem_id = seed_data["problem"].id
    await session.execute(
        update(problems).where(problems.c.id == problem_id).values(validator_type=ProblemValidatorType.INTERACTIVE)
    )
    await session.commit()
    seeds = {ordinal: (data, None) for ordinal, (data, _reference) in V1.items()}
    write_case_files(domain_case_root("contest") / problem_id, seeds)
    captured: list[list[tuple[int, bytes]]] = []

    async def compile_then_edit(*args: Any, **kwargs: Any) -> CompileResult:
        await publish_cases(engine, "contest", problem_id, {k: (v[0], None) for k, v in V2.items()})
        return CompileResult(success=True, exit_code=0, compile_log="", artifact_data=b"bin")

    async def replay(**kwargs: Any) -> tuple[Any, None]:
        captured.append(list(kwargs["test_cases"]))
        await publish_cases(engine, "contest", problem_id, {k: (v[0], None) for k, v in V3.items()})
        return SimpleNamespace(classification=SimpleNamespace(verdict=Verdict.AC), wall_time_ms=3, memory_kb=8), None

    prepared = SimpleNamespace(compile_result=SimpleNamespace(success=True, artifact_data=b"validator"))
    monkeypatch.setattr(submission_job, "prepare_custom_validator", AsyncMock(return_value=prepared))
    monkeypatch.setattr(submission_job, "compile_submission", compile_then_edit)
    monkeypatch.setattr(submission_job, "run_custom_validator_submission", replay)

    judgment = await _judge_contest(engine, session, seed_data)

    assert captured == [[(1, V1[1][0]), (2, V1[2][0])]]
    assert (judgment.status, judgment.autojudge_verdict) == (JudgmentStatus.DONE, Verdict.AC)


# ---------------------------------------------------------------------------
# Arena submissions
# ---------------------------------------------------------------------------


async def _seed_arena(session: AsyncSession) -> tuple[str, str, dict[int, str]]:
    """Seed an Arena problem with V1, one submission, and its judgment."""
    language = _make_language(session)
    user = _make_arena_user(session)
    await session.flush()
    problem = ArenaProblem(
        arena_number=1,
        title="Arena Snapshot",
        owner_id=user.id,
        problem_statement="<p>Echo.</p>",
        validator_type=ProblemValidatorType.STANDARD,
    )
    session.add(problem)
    await session.flush()
    cases = [ArenaTestCase(problem_id=problem.id, ordinal=ordinal) for ordinal in V1]
    session.add_all(cases)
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
    judgment = ArenaSubmissionJudgment(submission_id=submission.id, status=JudgmentStatus.QUEUED.value)
    session.add(judgment)
    await session.commit()
    write_case_files(domain_case_root("arena") / problem.id, V1)
    return problem.id, judgment.id, {case.ordinal: case.id for case in cases}


async def _judge_arena(engine: AsyncEngine, session: AsyncSession, judgment_id: str) -> str:
    await session.close()
    async with open_db(engine) as db:
        queued = await db.get_arena_submission_for_judging(judgment_id)
        await arena_submission_job.process_arena_submission_job(
            submission=queued,
            db=db,
            valkey=AsyncMock(),
            pool_manager=_pool(),
            language_registry=REGISTRY,
            docker_client=AsyncMock(),
            executor=None,  # type: ignore[arg-type]
            worker_id="worker-1",
            attempt_token="worker-1:attempt",
        )
    async with AsyncSession(engine) as reader:
        judgment = await reader.get(ArenaSubmissionJudgment, judgment_id)
        assert judgment is not None and judgment.status == JudgmentStatus.DONE.value
        return str(judgment.autojudge_verdict)


async def test_arena_job_judges_its_dispatch_snapshot(
    engine: AsyncEngine, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id, judgment_id, _ = await _seed_arena(session)
    seen = _patch_job(monkeypatch, arena_submission_job, engine, "arena", problem_id)

    verdict = await _judge_arena(engine, session, judgment_id)

    assert seen == V1_SEEN
    assert verdict == Verdict.AC.value


async def test_arena_job_finishes_when_its_failing_case_is_deleted(
    engine: AsyncEngine, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id, judgment_id, _ = await _seed_arena(session)
    await enforce_sqlite_foreign_keys(engine)
    seen = _patch_job(
        monkeypatch,
        arena_submission_job,
        engine,
        "arena",
        problem_id,
        after_first={1: V3[1]},
        deleted=(2,),
        verdicts=(Verdict.AC, Verdict.WA),
    )

    verdict = await _judge_arena(engine, session, judgment_id)

    assert seen == V1_SEEN
    assert verdict == Verdict.WA.value, "the verdict comes from the snapshot"
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                select(
                    arena_submission_test_results.c.test_case_id,
                    arena_submission_test_results.c.test_case_ordinal,
                    arena_submission_test_results.c.verdict,
                )
            )
        ).all()
        judged = await conn.scalar(
            select(arena_submission_judgments.c.test_data_generation).where(
                arena_submission_judgments.c.id == judgment_id
            )
        )
        current = await conn.scalar(
            select(arena_problems.c.artifact_generation).where(arena_problems.c.id == problem_id)
        )
    # The deleted case keeps its row, with its snapshot ordinal and no case id (#14).
    assert [tuple(row) for row in rows] == [(None, 2, Verdict.WA.value)]
    # The judgment records the publication it ran; the edits since have moved past it.
    assert judged is not None and judged < current


# ---------------------------------------------------------------------------
# Solution tests and profiling
# ---------------------------------------------------------------------------


async def _seed_solution_test(session: AsyncSession, problem: Problem, language_id: str) -> str:
    run_id = str(uuid.uuid4())
    await session.execute(
        solution_test_runs.insert().values(
            id=run_id,
            problem_id=problem.id,
            language_id=language_id,
            source_code="print('x')",
            source_hash="0" * 64,
            source_size_bytes=12,
            status=JudgmentStatus.QUEUED,
            triggered_by_label="judge-1",
        )
    )
    await session.commit()
    return run_id


async def _run_solution_test(engine: AsyncEngine, session: AsyncSession, run_id: str) -> dict[str, Any]:
    await session.close()
    async with open_db(engine) as db:
        run = await db.get_solution_test_run_for_judging(run_id)
        await solution_test_job.process_solution_test_job(
            run,
            db,
            _pool(),
            REGISTRY,
            AsyncMock(),
            None,
            "worker-1",
            "worker-1:attempt",  # type: ignore[arg-type]
        )
    async with engine.connect() as conn:
        return dict((await conn.execute(select(solution_test_runs))).mappings().one())


async def test_solution_test_job_runs_its_dispatch_snapshot(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    problem = seed_data["problem"]
    run_id = await _seed_solution_test(session, problem, seed_data["language"].id)
    write_case_files(domain_case_root("contest") / problem.id, V1)
    seen = _patch_job(monkeypatch, solution_test_job, engine, "contest", problem.id)

    run = await _run_solution_test(engine, session, run_id)

    assert seen == V1_SEEN
    assert (run["status"], run["verdict"]) == (JudgmentStatus.DONE, Verdict.AC)


async def test_solution_test_keeps_a_deleted_case_with_a_null_reference(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    problem = seed_data["problem"]
    case_ids = {case.ordinal: case.id for case in seed_data["test_cases"]}
    run_id = await _seed_solution_test(session, problem, seed_data["language"].id)
    write_case_files(domain_case_root("contest") / problem.id, V1)
    await enforce_sqlite_foreign_keys(engine)
    seen = _patch_job(
        monkeypatch, solution_test_job, engine, "contest", problem.id, after_first={1: V3[1]}, deleted=(2,)
    )

    run = await _run_solution_test(engine, session, run_id)

    assert seen == V1_SEEN
    assert (run["status"], run["verdict"]) == (JudgmentStatus.DONE, Verdict.AC)
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                select(solution_test_case_results.c.ordinal, solution_test_case_results.c.test_case_id).order_by(
                    solution_test_case_results.c.ordinal
                )
            )
        ).all()
    assert [tuple(row) for row in rows] == [(1, case_ids[1]), (2, None)]


async def _seed_profiling(session: AsyncSession, problem: Problem, language_id: str) -> str:
    source = "int main() { return 0; }"
    run = ProfilingRun(
        problem_id=problem.id,
        language_id=language_id,
        source_code=source,
        source_hash=hashlib.sha256(source.encode()).hexdigest(),
        status=ProfilingStatus.QUEUED,
        safety_factor=1.5,
    )
    session.add(run)
    await session.commit()
    return run.id


async def _run_profiling(engine: AsyncEngine, session: AsyncSession, run_id: str) -> ProfilingStatus:
    await session.close()
    async with open_db(engine) as db:
        run = await db.get_profiling_run_for_judging(run_id)
        await profiling_job.process_profiling_job(
            run,
            db,
            _pool(),
            REGISTRY,
            AsyncMock(),
            None,
            "worker-1",
            "worker-1:attempt",  # type: ignore[arg-type]
        )
    async with AsyncSession(engine) as reader:
        stored = await reader.get(ProfilingRun, run_id)
        assert stored is not None
        return stored.status


async def test_profiling_job_measures_its_dispatch_snapshot(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    problem = seed_data["problem"]
    run_id = await _seed_profiling(session, problem, seed_data["language"].id)
    write_case_files(domain_case_root("contest") / problem.id, V1)
    seen = _patch_job(monkeypatch, profiling_job, engine, "contest", problem.id)

    status = await _run_profiling(engine, session, run_id)

    assert seen == V1_SEEN
    assert status == ProfilingStatus.DONE


async def test_profiling_job_finishes_when_an_unmeasured_case_is_deleted(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    problem = seed_data["problem"]
    case_ids = {case.ordinal: case.id for case in seed_data["test_cases"]}
    run_id = await _seed_profiling(session, problem, seed_data["language"].id)
    write_case_files(domain_case_root("contest") / problem.id, V1)
    await enforce_sqlite_foreign_keys(engine)
    seen = _patch_job(monkeypatch, profiling_job, engine, "contest", problem.id, after_first={1: V3[1]}, deleted=(2,))

    status = await _run_profiling(engine, session, run_id)

    assert seen == V1_SEEN
    assert status == ProfilingStatus.DONE
    async with engine.connect() as conn:
        rows = (await conn.execute(select(profiling_case_results.c.test_case_id))).scalars().all()
    assert rows == [case_ids[1]]
