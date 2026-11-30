#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
Non-scoring solution-test job processing pipeline.

A judge or admin runs a candidate solution against a contest problem's real
compiler, sandbox, limits, test cases, and custom validator, and sees a verdict —
with zero effect on the competition.

The signature deliberately takes **no** ``valkey`` handle, following the
profiling pipeline: publishing a verdict event, invalidating the scoreboard
cache, or creating a balloon task is then structurally impossible here rather
than merely test-enforced.

Provides:
- process_solution_test_job() — full compile → run → persist verdict pipeline
"""

import logging
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial

import docker

from autojudge.checker_case import PreparedOutputChecker
from autojudge.checker_wiring import build_checker_judge, case_verdict, check_repeated_case, checked_case_attempt
from autojudge.compiler import compile_submission
from autojudge.custom_validator_submission import (
    PreparedCustomValidator,
    prepare_custom_validator,
    run_custom_validator_submission,
)
from autojudge.db import DatabaseAccess
from autojudge.languages import LanguageConfig
from autojudge.metrics import SOLUTION_TEST_DURATION_SECONDS, SOLUTION_TEST_VERDICTS_TOTAL
from autojudge.pool import PoolExhaustedError, PoolManager, PoolShutdownError
from autojudge.repetitions import _run_repeated_test_case
from autojudge.standard_case_attempts import CaseContainer, run_standard_case
from autojudge.testcase_snapshot import TestCaseDataError, TestCaseSnapshot
from autojudge.types import ProblemLimits, QueuedSolutionTestRun, QueueEntry, SubmissionSource
from autojudge.verdict import CaseResult, aggregate_verdict, worst_resource_usage
from shared.enumerations import Verdict
from shared.language_registry import get_language

logger = logging.getLogger(__name__)

_CASE_DETAIL_MAX_BYTES = 10 * 1024
_TRUNCATION_MARKER = b"\n[truncated at 10 KB]"


def _bounded_case_detail(value: bytes) -> bytes:
    """Bound one case-detail value to 10 KiB, including its truncation marker."""
    if len(value) <= _CASE_DETAIL_MAX_BYTES:
        return value
    content_limit = _CASE_DETAIL_MAX_BYTES - len(_TRUNCATION_MARKER)
    return value[:content_limit] + _TRUNCATION_MARKER


async def _run_interactive(
    *,
    solution_test_run: QueuedSolutionTestRun,
    snapshot: TestCaseSnapshot,
    db: DatabaseAccess,
    prepared: PreparedCustomValidator,
    language: LanguageConfig,
    limits: ProblemLimits,
    artifact_data: bytes,
    compile_log: str | None,
    pool_manager: PoolManager,
    language_registry: dict[str, LanguageConfig],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    attempt_token: str,
    on_progress: Callable[[], Awaitable[None]] | None,
    dispatch_id: str,
) -> None:
    """Replay the custom validator once per case and persist the run's verdict.

    The validator replay inherently stops at the first case that does not end
    ``AC``, and that case's verdict is the run's verdict — this is
    ``run_custom_validator_submission``'s contract, not a choice made here.
    """
    run_id = solution_test_run.solution_test_run_id
    started = time.monotonic()
    try:
        interactive_result, _ = await run_custom_validator_submission(
            domain="contest",
            judgment_id=run_id,
            problem_id=solution_test_run.problem_id,
            contestant_language=language,
            contestant_artifact=artifact_data,
            limits=limits,
            test_cases=snapshot.inputs,
            db=db,
            pool_manager=pool_manager,
            language_registry=language_registry,
            docker_client=docker_client,
            executor=executor,
            prepared=prepared,
            user_language_id=solution_test_run.language_id,
            attempt_target="solution_test",
            attempt_token=attempt_token,
            on_progress=on_progress,
            dispatch_id=dispatch_id,
        )
    finally:
        SOLUTION_TEST_DURATION_SECONDS.labels(language_id=solution_test_run.language_id).observe(
            time.monotonic() - started
        )

    if interactive_result is None:
        await db.set_solution_test_failed(
            run_id,
            "The custom validator produced no result.",
            compile_log=compile_log,
            attempt_token=attempt_token,
        )
        return

    verdict = interactive_result.classification.verdict
    if verdict is None:
        await db.set_solution_test_failed(
            run_id,
            "Custom validator failed twice without a clean exit.",
            compile_log=compile_log,
            attempt_token=attempt_token,
        )
        return

    SOLUTION_TEST_VERDICTS_TOTAL.labels(verdict=verdict.value, language_id=solution_test_run.language_id).inc()
    await db.set_solution_test_done(
        run_id,
        attempt_token=attempt_token,
        verdict=verdict,
        compile_log=compile_log,
        max_wall_time_ms=interactive_result.wall_time_ms,
        max_memory_kb=interactive_result.memory_kb,
    )


async def process_solution_test_job(
    solution_test_run: QueuedSolutionTestRun,
    db: DatabaseAccess,
    pool_manager: PoolManager,
    language_registry: dict[str, LanguageConfig],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    worker_id: str,
    attempt_token: str,
    on_progress: Callable[[], Awaitable[None]] | None = None,
    queue_entry: QueueEntry | None = None,
) -> None:
    """
    Execute one non-scoring solution test end to end.

    Ordinary problems run *every* test case and aggregate with
    ``aggregate_verdict``, exactly like a real submission — this is where the
    pipeline differs from profiling, which stops at the first non-``AC`` case.

    Args:
        solution_test_run: Solution-test run payload loaded from the database.
        db: Open worker database accessor.
        pool_manager: Container pool manager.
        language_registry: Active language registry.
        docker_client: Synchronous Docker client.
        executor: ThreadPoolExecutor for Docker SDK calls.
        worker_id: Stable worker identity string.
        attempt_token: Attempt-scoped claim; every write below is fenced on it,
            so an attempt whose run was taken over writes nothing.
        on_progress: Queue-only callback renewing the job's ownership before every
            case attempt, in both judge modes. Does not give this pipeline a
            Valkey handle or permission to publish events.
        queue_entry: How the job reached the queue, recorded in the
            diagnostics history; ``None`` means since its creation.
    """
    run_id = solution_test_run.solution_test_run_id

    await db.set_solution_test_dispatched(run_id, worker_id, attempt_token)
    dispatch_id = await db.open_judge_dispatch(
        domain="contest",
        owner_id=run_id,
        attempt_token=attempt_token,
        queue_entry=queue_entry or QueueEntry(),
        attempt_target="solution_test",
    )
    # Taken once, right after the claim and before compilation: an edit published
    # while this run compiles or executes cannot change the cases it runs.
    try:
        snapshot = await db.load_test_case_snapshot("contest", solution_test_run.problem_id)
    except TestCaseDataError as exc:
        await db.set_solution_test_failed(run_id, str(exc), attempt_token=attempt_token)
        return

    try:
        language = get_language(language_registry, solution_test_run.language_id)
    except KeyError as exc:
        await db.set_solution_test_failed(run_id, str(exc), attempt_token=attempt_token)
        return

    try:
        limits = await db.get_problem_limits(solution_test_run.problem_id, solution_test_run.language_id)
        prepared_validator = await prepare_custom_validator(
            domain="contest",
            judgment_id=run_id,
            problem_id=solution_test_run.problem_id,
            db=db,
            language_registry=language_registry,
            docker_client=docker_client,
            executor=executor,
            dispatch_state=snapshot.validator,
        )
    except Exception as exc:
        await db.set_solution_test_failed(run_id, f"Custom validator unavailable: {exc}", attempt_token=attempt_token)
        return

    if prepared_validator is not None and (
        not prepared_validator.compile_result.success or prepared_validator.compile_result.artifact_data is None
    ):
        await db.set_solution_test_failed(
            run_id,
            f"Custom validator compilation failed: {prepared_validator.compile_result.compile_log}",
            attempt_token=attempt_token,
        )
        return

    compile_result = await compile_submission(
        SubmissionSource(judgment_id=run_id, submission_id=run_id, source_code=solution_test_run.source_code),
        language,
        docker_client,
        executor,
    )
    if not compile_result.success:
        SOLUTION_TEST_VERDICTS_TOTAL.labels(verdict=Verdict.CE.value, language_id=solution_test_run.language_id).inc()
        await db.set_solution_test_done(
            run_id,
            attempt_token=attempt_token,
            verdict=Verdict.CE,
            compile_log=compile_result.compile_log,
        )
        return

    await db.set_solution_test_running(run_id, attempt_token)
    compile_log = compile_result.compile_log or None

    if prepared_validator is not None and not isinstance(prepared_validator, PreparedOutputChecker):
        await _run_interactive(
            solution_test_run=solution_test_run,
            snapshot=snapshot,
            db=db,
            prepared=prepared_validator,
            language=language,
            limits=limits,
            artifact_data=compile_result.artifact_data or b"",
            compile_log=compile_log,
            pool_manager=pool_manager,
            language_registry=language_registry,
            docker_client=docker_client,
            executor=executor,
            attempt_token=attempt_token,
            on_progress=on_progress,
            dispatch_id=dispatch_id,
        )
        return

    case_container = CaseContainer(pool_manager, solution_test_run.language_id)
    try:
        case_container.container_id = await pool_manager.acquire(solution_test_run.language_id)
    except (PoolExhaustedError, PoolShutdownError) as exc:
        await db.set_solution_test_failed(run_id, str(exc), compile_log=compile_log, attempt_token=attempt_token)
        return

    checker_judge = build_checker_judge(
        prepared_validator,
        limits=limits,
        user_language_id=solution_test_run.language_id,
        pool_manager=pool_manager,
        db=db,
        target="solution_test",
        owner_id=run_id,
        attempt_token=attempt_token,
        on_progress=on_progress,
        docker_client=docker_client,
        executor=executor,
    )
    started = time.monotonic()
    try:
        case_results: list[CaseResult] = []
        await db.mark_dispatch_cases_started(dispatch_id)

        for test_case in snapshot.cases:
            input_data = test_case.input_data
            # An output checker replaces the comparator: never compare a checker
            # case. Its optional reference is what the run excerpt shows instead.
            expected_output = None if checker_judge is not None else test_case.expected_output
            outcome = await run_standard_case(
                ordinal=test_case.ordinal,
                container=case_container,
                run_repetitions=partial(
                    _run_repeated_test_case,
                    language=language,
                    limits=limits,
                    artifact_data=compile_result.artifact_data or b"",
                    input_data=input_data,
                    expected_output=expected_output,
                    docker_client=docker_client,
                    executor=executor,
                ),
                dispatch_id=dispatch_id,
                record_attempt=partial(
                    db.record_standard_case_attempt,
                    domain="contest",
                    owner_id=run_id,
                    attempt_token=attempt_token,
                    attempt_target="solution_test",
                ),
                on_progress=on_progress,
                log_label="running a solution test",
                log_context={
                    "solution_test_run_id": run_id,
                    "problem_id": solution_test_run.problem_id,
                    "language_id": solution_test_run.language_id,
                },
            )
            repeated_result = outcome.result
            checked = await check_repeated_case(checker_judge, test_case, repeated_result)
            verdict = case_verdict(repeated_result, checked)
            shown_output = expected_output if expected_output is not None else test_case.reference_output or b""

            await db.insert_solution_test_case_result(
                solution_test_run_id=run_id,
                test_case_id=test_case.test_case_id,
                ordinal=test_case.ordinal,
                verdict=verdict,
                wall_time_ms=repeated_result.total_wall_time_ms,
                memory_kb=repeated_result.peak_memory_kb,
                output_bytes=repeated_result.peak_output_bytes,
                exit_code=repeated_result.exit_code,
                exit_signal=repeated_result.exit_signal,
                input_excerpt=_bounded_case_detail(input_data),
                expected_output_excerpt=_bounded_case_detail(shown_output),
                stdout_excerpt=_bounded_case_detail(repeated_result.stdout_excerpt),
                stderr_excerpt=repeated_result.stderr_excerpt,
                attempt_token=attempt_token,
                case_attempt=checked_case_attempt(outcome.attempt, checked),
                internal_failure=verdict is None,
            )
            if verdict is None:
                # Only an output checker's internal failure leaves a run without a
                # verdict; a solution test then fails as a whole, never contained.
                message = checked.failure_message if checked is not None else "The case produced no verdict."
                await db.set_solution_test_failed(run_id, message, compile_log=compile_log, attempt_token=attempt_token)
                return
            case_results.append(
                CaseResult(
                    verdict=verdict,
                    wall_time_ms=repeated_result.total_wall_time_ms,
                    memory_kb=repeated_result.peak_memory_kb,
                    output_bytes=repeated_result.peak_output_bytes,
                    peak_pids=repeated_result.peak_pids,
                    exit_code=repeated_result.exit_code,
                    exit_signal=repeated_result.exit_signal,
                    stdout_excerpt=repeated_result.stdout_excerpt,
                    stderr_excerpt=repeated_result.stderr_excerpt,
                )
            )

        final_verdict = aggregate_verdict(case_results)
        resource_peak = worst_resource_usage(case_results)
        SOLUTION_TEST_VERDICTS_TOTAL.labels(
            verdict=final_verdict.value, language_id=solution_test_run.language_id
        ).inc()
        await db.set_solution_test_done(
            run_id,
            attempt_token=attempt_token,
            verdict=final_verdict,
            compile_log=compile_log,
            max_wall_time_ms=resource_peak["peak_wall_time_ms"],
            max_memory_kb=resource_peak["peak_memory_kb"],
        )
    except (PoolExhaustedError, PoolShutdownError) as exc:
        await db.set_solution_test_failed(run_id, str(exc), compile_log=compile_log, attempt_token=attempt_token)
        return
    finally:
        SOLUTION_TEST_DURATION_SECONDS.labels(language_id=solution_test_run.language_id).observe(
            time.monotonic() - started
        )
        if case_container.container_id is not None:
            with suppress(Exception):
                await pool_manager.release(case_container.container_id)
        if checker_judge is not None:
            await checker_judge.close()
