#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
Run phase of the judge pipeline.

Public API
----------
    run_test_case(container_id, language, limits, artifact_data,
                  input_data, expected_output, docker_client, executor) -> RunResult

Async. All Docker SDK calls are dispatched to a ThreadPoolExecutor via
run_in_executor, keeping the asyncio event loop free.

Re-exports
----------
Types that callers previously imported from this module are re-exported here
for backward compatibility. Prefer importing from autojudge.types directly.
"""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

import docker
import docker.errors

from autojudge.compiler import compile_submission
from autojudge.config import settings
from autojudge.container_io import (
    _get_file_bytes_safe,
    _get_file_bytes_strict,
    _get_file_size_safe,
    _get_file_text_safe,
    _put_bytes,
)
from autojudge.languages import SANDBOX_DIR, STDERR_PATH, STDOUT_PATH, LanguageConfig
from autojudge.metrics import RUN_CPU_TIME_SECONDS, RUN_MEMORY_KB, RUN_TIMEOUT_TOTAL, RUN_WALL_TIME_SECONDS
from autojudge.sandbox import (
    ISOLATE_META_PATH,
    _parse_isolate_meta,
    _read_isolate_cgroup_peak_pids,
    _resolve_peak_pids,
    _runtime_isolate_dirs,
    _sync_isolate_cleanup,
    _sync_isolate_init,
    _sync_reset_run_artifacts,
    _sync_run_isolate,
)
from autojudge.types import CompileResult, IsolateError, IsolateMeta, ProblemLimits, RunResult, SubmissionSource
from autojudge.verdict import compare_output
from shared.enumerations import Verdict

# Re-exports: callers that imported these from autojudge.runner before the
# split can continue to do so without changes.
__all__ = [
    "run_test_case",
    "compile_submission",
    "CompileResult",
    "IsolateError",
    "ProblemLimits",
    "RunResult",
    "SubmissionSource",
    "_parse_isolate_meta",
    "_resolve_peak_pids",
    "_runtime_isolate_dirs",
]

logger = logging.getLogger(__name__)

# Thresholds for classifying a signal kill as suspicious sandbox breakage rather
# than a genuine crash of the contestant program. A real program (even one that
# crashes immediately) loads its runtime first, so it accumulates a few MB of
# cgroup memory and usually produces output or stderr. The infrastructure kills
# observed in production die in single-digit milliseconds with well under 1 MB.
_SUSPICIOUS_SG_MAX_WALL_MS = 50
_SUSPICIOUS_SG_MAX_MEMORY_KB = 1024


def _is_suspicious_signal_kill(meta: IsolateMeta, *, stdout_size: int | None, stderr_excerpt: bytes) -> bool:
    """
    Return whether a signal-killed run looks like sandbox breakage, not a user crash.

    A genuine contestant crash leaves traces: runtime memory (a few MB), some
    stdout, stderr text, or measurable execution time. A process killed by the
    judge environment at exec time shows none of them. Callers treat a True
    result as a recoverable judge error (container recycle + one retry) instead
    of assigning the contestant an RE verdict.

    Args:
        meta: Parsed isolate meta for the run.
        stdout_size: Size of the stdout file in bytes, or None when unreadable.
        stderr_excerpt: Captured stderr bytes (already truncated).

    Returns:
        True when the kill signature matches infrastructure breakage.
    """
    return (
        meta.status == "SG"
        and not stderr_excerpt
        and not stdout_size
        and meta.wall_time_ms is not None
        and meta.wall_time_ms <= _SUSPICIOUS_SG_MAX_WALL_MS
        and meta.memory_kb is not None
        and meta.memory_kb <= _SUSPICIOUS_SG_MAX_MEMORY_KB
    )


def outer_timeout_seconds(inner_wall_limit_s: float) -> float:
    """
    Derive the outer asyncio safety timeout from the inner isolate wall-time budget.

    The outer timeout bounds the whole Docker exec round trip, not just the contestant's
    program: exec_create + exec_start + attach costs tens to hundreds of milliseconds of
    infrastructure overhead that has nothing to do with the problem's time limit. Scaling it
    purely off that limit therefore fires on Docker latency alone for short budgets -- and
    repetitions reach that regime by design, because each repetition is launched with whatever
    is left of the test case's shared budget (see ``_run_repeated_test_case``). The fixed
    allowance is a floor under the multiplier, never a replacement for it, and it never reaches
    the contestant: isolate enforces ``--time``/``--wall-time`` inside the box.

    Args:
        inner_wall_limit_s: Wall-time budget handed to isolate for this execution, in seconds.

    Returns:
        Seconds to wait for the isolate exec before treating the sandbox as wedged.
    """
    return max(
        inner_wall_limit_s * settings.OUTER_TIMEOUT_MULTIPLIER,
        inner_wall_limit_s + settings.OUTER_TIMEOUT_FIXED_OVERHEAD_S,
    )


async def run_test_case(
    container_id: str,
    language: LanguageConfig,
    limits: ProblemLimits,
    artifact_data: bytes,
    input_data: bytes,
    expected_output: bytes | None,
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
) -> RunResult:
    """
    Run the submission artifact against one test case inside a pool container.

    Steps:
    1. Inject artifact and input into /sandbox/.
    2. Reset the isolate box and stale output files.
    3. Execute the language command via isolate --run.
    4. Enforce an outer safety timeout around the isolate invocation.
    5. Parse the isolate meta file and classify verdicts.
    6. Read stdout/stderr excerpts and compare output when execution succeeds.

    ``expected_output=None`` defers validation to an output checker (#381): a run
    that exits normally within every limit is never compared here. It returns a
    pending ``AC`` -- meaning only "ran cleanly" -- carrying its complete stdout in
    ``captured_stdout``, read strictly so a failed read is retried instead of
    becoming an empty output. Execution verdicts (TLE, MLE, OLE, RE) are the same
    on both paths.

    The container is NOT removed here — the worker's finally block handles
    destruction via PoolManager.release() after all test cases finish. The one
    exception is the outer safety timeout, which has to SIGKILL the container to
    stop a wedged exec; the container is dead when that path returns its TLE, and
    the next call on it fails with a recoverable 409 that makes the caller recycle.

    Args:
        container_id: Docker container ID obtained from PoolManager.acquire().
        language: Language configuration.
        limits: Time and memory limits, already adjusted for language multiplier.
        artifact_data: Raw bytes of the compiled artifact.
        input_data: Raw bytes of the test case input file.
        expected_output: Raw bytes of the expected output file, or ``None`` when
            an output checker validates the run instead.
        docker_client: Synchronous Docker client.
        executor: ThreadPoolExecutor for blocking Docker SDK calls.

    Returns:
        RunResult with the verdict and resource usage metrics.
    """
    loop = asyncio.get_running_loop()
    cpu_limit_s = limits.time_limit_ms / 1000.0
    inner_wall_limit_s = cpu_limit_s * settings.ISOLATE_WALL_TIME_MULTIPLIER
    outer_timeout_s = outer_timeout_seconds(inner_wall_limit_s)
    # The configured global limit is a hard ceiling over the problem's own limit,
    # never a fallback: the problem always states one.
    effective_output_limit = min(settings.OUTPUT_LIMIT_BYTES, limits.output_limit_in_bytes)

    try:
        container = await loop.run_in_executor(
            executor,
            docker_client.containers.get,
            container_id,
        )
    except docker.errors.NotFound:
        logger.error(f"Pool container '{container_id[:12]}' not found — was it killed externally?")
        return RunResult(verdict=Verdict.RE, exit_code=-1)
    except Exception as exc:
        logger.error(f"Failed to look up pool container '{container_id[:12]}': {str(exc)}")
        return RunResult(verdict=Verdict.RE, exit_code=-1)

    try:
        await loop.run_in_executor(executor, _put_bytes, container, artifact_data, language.artifact_path)
        await loop.run_in_executor(executor, _put_bytes, container, input_data, f"{SANDBOX_DIR}/input")
    except docker.errors.NotFound:
        logger.error(
            "put_archive returned 404 — /sandbox missing inside container "
            f"'{container_id[:12]}'. This indicates a pool warmup failure."
        )
        return RunResult(verdict=Verdict.RE, exit_code=-1)
    except Exception as exc:
        logger.error(f"File injection failed on container '{container_id[:12]}': {str(exc)}")
        return RunResult(verdict=Verdict.RE, exit_code=-1)

    try:
        await loop.run_in_executor(executor, _sync_reset_run_artifacts, container)
        await loop.run_in_executor(executor, _sync_isolate_init, container)
    except IsolateError as exc:
        raise exc
    except Exception as exc:
        logger.error(f"Isolate initialization failed on container '{container_id[:12]}': {str(exc)}")
        raise IsolateError(str(exc)) from exc

    exec_future = loop.run_in_executor(
        executor,
        _sync_run_isolate,
        container,
        language,
        limits,
        cpu_limit_s,
        inner_wall_limit_s,
        effective_output_limit,
    )

    try:
        isolate_exit_code = await asyncio.wait_for(exec_future, timeout=outer_timeout_s)
    except TimeoutError:
        # Docker exposes no way to kill a single exec, so stopping a wedged isolate means
        # destroying its container. The container is therefore dead from here on: the caller
        # must not reuse it. It does not have to be told explicitly -- the next exec on it
        # raises a 409 that is_recoverable_isolate_runtime_error() classifies as recoverable,
        # so the job recycles the container and retries that test case -- but the kill is
        # logged because it is otherwise invisible, and a run of these means the outer
        # allowance is too tight for this host rather than that submissions are slow.
        with suppress(Exception):
            await loop.run_in_executor(executor, lambda: container.kill(signal="SIGKILL"))
        RUN_TIMEOUT_TOTAL.labels(language_id=language.id, timeout_kind="outer_asyncio").inc()
        logger.warning(
            f"Outer safety timeout ({outer_timeout_s:.3f}s) fired for language '{language.id}' on "
            f"container '{container_id[:12]}' at a {limits.time_limit_ms}ms limit; the container was "
            "destroyed to stop the exec and this test case is reported as TLE without reading the "
            "isolate meta file. Raise NOCA_JUDGE_OUTER_TIMEOUT_FIXED_OVERHEAD_S if this repeats."
        )
        return RunResult(verdict=Verdict.TLE, wall_time_ms=int(inner_wall_limit_s * 1000))

    cgroup_peak_pids = await loop.run_in_executor(executor, _read_isolate_cgroup_peak_pids, container)
    with suppress(Exception):
        await loop.run_in_executor(executor, _sync_isolate_cleanup, container)

    meta_text = await loop.run_in_executor(executor, _get_file_text_safe, container, ISOLATE_META_PATH, 32 * 1024)
    if meta_text is None:
        raise IsolateError("Missing isolate meta file after execution")
    meta = _parse_isolate_meta(meta_text, isolate_exit_code=isolate_exit_code)
    peak_pids = _resolve_peak_pids(meta.peak_pids, cgroup_peak_pids)

    if meta.wall_time_ms is not None:
        RUN_WALL_TIME_SECONDS.labels(language_id=language.id).observe(meta.wall_time_ms / 1000)
    if meta.cpu_time_ms is not None:
        RUN_CPU_TIME_SECONDS.labels(language_id=language.id).observe(meta.cpu_time_ms / 1000)
    if meta.memory_kb is not None:
        RUN_MEMORY_KB.labels(language_id=language.id).observe(float(meta.memory_kb))

    stdout_size = await loop.run_in_executor(executor, _get_file_size_safe, container, STDOUT_PATH)
    if stdout_size is not None and stdout_size >= effective_output_limit:
        return RunResult(
            verdict=Verdict.OLE,
            exit_code=meta.exit_code,
            exit_signal=meta.exit_signal,
            wall_time_ms=meta.wall_time_ms,
            memory_kb=meta.memory_kb,
            output_bytes=stdout_size,
            peak_pids=peak_pids,
            stdout_excerpt=await loop.run_in_executor(
                executor, _get_file_bytes_safe, container, STDOUT_PATH, settings.STDOUT_EXCERPT_BYTES
            ),
        )

    if meta.status == "TO":
        RUN_TIMEOUT_TOTAL.labels(language_id=language.id, timeout_kind="isolate_meta_TO").inc()
        return RunResult(
            verdict=Verdict.TLE,
            exit_code=meta.exit_code,
            exit_signal=meta.exit_signal,
            wall_time_ms=meta.wall_time_ms,
            memory_kb=meta.memory_kb,
            output_bytes=stdout_size,
            peak_pids=peak_pids,
        )

    if meta.cg_oom_killed:
        return RunResult(
            verdict=Verdict.MLE,
            exit_code=meta.exit_code,
            exit_signal=meta.exit_signal,
            wall_time_ms=meta.wall_time_ms,
            memory_kb=meta.memory_kb,
            output_bytes=stdout_size,
            peak_pids=peak_pids,
        )

    if (
        meta.status == "SG"
        and meta.exit_signal == 11
        and meta.memory_kb is not None
        and meta.memory_kb >= limits.memory_limit_kb
    ):
        return RunResult(
            verdict=Verdict.MLE,
            exit_code=meta.exit_code,
            exit_signal=meta.exit_signal,
            wall_time_ms=meta.wall_time_ms,
            memory_kb=meta.memory_kb,
            output_bytes=stdout_size,
            peak_pids=peak_pids,
        )

    if meta.status in {"RE", "SG"}:
        stderr_excerpt = await loop.run_in_executor(
            executor, _get_file_bytes_safe, container, STDERR_PATH, settings.STDERR_EXCERPT_BYTES
        )
        if _is_suspicious_signal_kill(meta, stdout_size=stdout_size, stderr_excerpt=stderr_excerpt):
            raise IsolateError(
                "suspicious sandbox signal kill: process died in "
                f"{meta.wall_time_ms}ms with {meta.memory_kb}KB, no output and no stderr "
                f"(exitsig={meta.exit_signal}) — treating as judge-environment failure, not a contestant crash"
            )
        return RunResult(
            verdict=Verdict.RE,
            exit_code=meta.exit_code,
            exit_signal=meta.exit_signal,
            wall_time_ms=meta.wall_time_ms,
            memory_kb=meta.memory_kb,
            output_bytes=stdout_size,
            peak_pids=peak_pids,
            stderr_excerpt=stderr_excerpt,
        )

    if expected_output is None:
        captured = await loop.run_in_executor(
            executor, _get_file_bytes_strict, container, STDOUT_PATH, effective_output_limit
        )
        # The contestant's own stderr is part of its normal case result, kept even
        # when the checker later fails internally on this case.
        stderr_excerpt = await loop.run_in_executor(
            executor, _get_file_bytes_safe, container, STDERR_PATH, settings.STDERR_EXCERPT_BYTES
        )
        return RunResult(
            verdict=Verdict.AC,
            exit_code=meta.exit_code,
            exit_signal=meta.exit_signal,
            wall_time_ms=meta.wall_time_ms,
            memory_kb=meta.memory_kb,
            output_bytes=len(captured),
            peak_pids=peak_pids,
            stdout_excerpt=captured[: settings.STDOUT_EXCERPT_BYTES],
            stderr_excerpt=stderr_excerpt,
            captured_stdout=captured,
        )

    stdout = await loop.run_in_executor(executor, _get_file_bytes_safe, container, STDOUT_PATH, effective_output_limit)
    verdict = compare_output(stdout, expected_output)

    return RunResult(
        verdict=verdict,
        exit_code=meta.exit_code,
        exit_signal=meta.exit_signal,
        wall_time_ms=meta.wall_time_ms,
        memory_kb=meta.memory_kb,
        output_bytes=len(stdout),
        peak_pids=peak_pids,
        stdout_excerpt=stdout[: settings.STDOUT_EXCERPT_BYTES],
    )
