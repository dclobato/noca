#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run one test case across its configured repetitions under a shared time budget.

Shared by every judging loop -- Contest, Arena, solution test, profiling -- so
none of them grows its own repetition rule. Moved out of
:mod:`autojudge.submission_job` (#381), which had passed 500 lines.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import docker

from autojudge.languages import LanguageConfig
from autojudge.runner import run_test_case
from autojudge.types import ProblemLimits, RepetitionCaseResult, case_budget_ms
from shared.enumerations import Verdict


async def _run_repeated_test_case(
    *,
    container_id: str,
    language: LanguageConfig,
    limits: ProblemLimits,
    artifact_data: bytes,
    input_data: bytes,
    expected_output: bytes | None,
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    per_run_ceiling_ms: int | None = None,
) -> RepetitionCaseResult:
    """
    Run one test case across the problem repetition count under a shared time budget.

    ``limits.time_limit_ms`` is the limit for a single repetition, so the budget
    for the case is the product with ``limits.repetitions``. That budget is
    spent, not re-imposed per repetition: each run is launched with whatever is
    left, so a slow repetition borrows from a fast one and the case is TLE only
    once the whole budget is gone. TLE therefore means the *mean* run exceeded
    the stated limit, which is what makes repetitions smooth measurement noise
    instead of giving a submission N chances to get unlucky.

    ``per_run_ceiling_ms`` bounds a single execution on top of that. Judging a
    submission leaves it unset, because borrowing is the whole point of a
    problem's time limit. Profiling sets it, because the number it runs under is
    not a problem's limit at all but an infrastructure cap
    (``NOCA_JUDGE_PROFILING_MAX_CPU_TIME_SEC``) whose job is to bound *one*
    execution -- without it, a hung reference implementation would take the
    entire aggregate budget in its first run and hold a judge container for the
    whole of it.

    Args:
        container_id: Pool container to use.
        language: Language configuration.
        limits: Resource limits including repetition count.
        artifact_data: Compiled artifact bytes.
        input_data: Test case input bytes.
        expected_output: Expected output bytes for comparison, or ``None`` when an
            output checker validates the case: then the result carries the last
            repetition's complete stdout in ``captured_stdout``.
        docker_client: Synchronous Docker client.
        executor: ThreadPoolExecutor for Docker SDK calls.
        per_run_ceiling_ms: Hard ceiling for any single execution, or None to let
            one repetition draw on the whole remaining budget.

    Returns:
        RepetitionCaseResult with aggregated verdict and resource peaks.
    """

    remaining_budget_ms = case_budget_ms(limits)
    total_wall_time_ms = 0
    peak_memory_kb: int | None = None
    peak_output_bytes: int | None = None
    peak_pids: int | None = None
    stdout_excerpt = b""
    stderr_excerpt = b""
    exit_code: int | None = None
    exit_signal: int | None = None
    captured_stdout: bytes | None = None
    runs = 0

    for _ in range(max(1, limits.repetitions)):
        if remaining_budget_ms < 1:
            return RepetitionCaseResult(
                verdict=Verdict.TLE,
                total_wall_time_ms=total_wall_time_ms,
                peak_memory_kb=peak_memory_kb,
                peak_output_bytes=peak_output_bytes,
                peak_pids=peak_pids,
                exit_code=exit_code,
                exit_signal=exit_signal,
                stdout_excerpt=stdout_excerpt,
                stderr_excerpt=stderr_excerpt,
                runs=runs,
            )

        run_limit_ms = remaining_budget_ms
        if per_run_ceiling_ms is not None:
            run_limit_ms = min(run_limit_ms, per_run_ceiling_ms)
        repetition_limits = ProblemLimits(
            time_limit_ms=run_limit_ms,
            memory_limit_kb=limits.memory_limit_kb,
            pids_limit=limits.pids_limit,
            output_limit_in_bytes=limits.output_limit_in_bytes,
            repetitions=1,
        )
        run_result = await run_test_case(
            container_id=container_id,
            language=language,
            limits=repetition_limits,
            artifact_data=artifact_data,
            input_data=input_data,
            expected_output=expected_output,
            docker_client=docker_client,
            executor=executor,
        )
        runs += 1
        exit_code = run_result.exit_code
        exit_signal = run_result.exit_signal
        stdout_excerpt = run_result.stdout_excerpt or stdout_excerpt
        stderr_excerpt = run_result.stderr_excerpt or stderr_excerpt
        # Assigned, never merged: an empty last output must reach the checker as
        # empty, not as an earlier repetition's bytes.
        captured_stdout = run_result.captured_stdout

        if run_result.memory_kb is not None:
            peak_memory_kb = (
                run_result.memory_kb if peak_memory_kb is None else max(peak_memory_kb, run_result.memory_kb)
            )
        if run_result.output_bytes is not None:
            peak_output_bytes = (
                run_result.output_bytes
                if peak_output_bytes is None
                else max(peak_output_bytes, run_result.output_bytes)
            )
        if run_result.peak_pids is not None:
            peak_pids = run_result.peak_pids if peak_pids is None else max(peak_pids, run_result.peak_pids)

        if run_result.wall_time_ms is not None:
            total_wall_time_ms += run_result.wall_time_ms
            remaining_budget_ms = max(0, remaining_budget_ms - run_result.wall_time_ms)

        if run_result.verdict != Verdict.AC:
            return RepetitionCaseResult(
                verdict=run_result.verdict,
                total_wall_time_ms=total_wall_time_ms,
                peak_memory_kb=peak_memory_kb,
                peak_output_bytes=peak_output_bytes,
                peak_pids=peak_pids,
                exit_code=exit_code,
                exit_signal=exit_signal,
                stdout_excerpt=stdout_excerpt,
                stderr_excerpt=stderr_excerpt,
                runs=runs,
            )

    return RepetitionCaseResult(
        verdict=Verdict.AC,
        total_wall_time_ms=total_wall_time_ms,
        peak_memory_kb=peak_memory_kb,
        peak_output_bytes=peak_output_bytes,
        peak_pids=peak_pids,
        exit_code=exit_code,
        exit_signal=exit_signal,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        runs=runs,
        captured_stdout=captured_stdout,
    )
