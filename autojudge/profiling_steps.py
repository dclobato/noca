#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Steps of a profiling (Auto-Limit) run, kept apart from its main loop.

* :func:`prepare_profiling_checker` loads and compiles an output-checker
  problem's checker (#381). The checker then judges every case after the last
  repetition; its own measurements never feed the computed limits.
* :func:`run_profiling_case_with_retry` runs one case's repetitions, retrying
  once on a fresh container after a recoverable sandbox failure.
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

import docker

from autojudge.checker_case import OutputCheckerJudge
from autojudge.checker_wiring import build_checker_judge
from autojudge.custom_validator_submission import CustomValidatorUnavailableError, prepare_custom_validator
from autojudge.db import DatabaseAccess
from autojudge.languages import LanguageConfig
from autojudge.pool import PoolManager
from autojudge.repetitions import _run_repeated_test_case
from autojudge.runtime_utils import is_recoverable_isolate_runtime_error
from autojudge.standard_case_attempts import CaseContainer
from autojudge.types import (
    CustomValidatorDispatchState,
    IsolateError,
    ProblemLimits,
    QueuedProfilingRun,
    RepetitionCaseResult,
)

logger = logging.getLogger(__name__)


async def prepare_profiling_checker(
    db: DatabaseAccess,
    profiling_run: QueuedProfilingRun,
    *,
    attempt_token: str,
    language_registry: dict[str, LanguageConfig],
    pool_manager: PoolManager,
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    repetition_count: int,
    hard_limits: ProblemLimits,
    compile_log: str | None,
    dispatch_state: CustomValidatorDispatchState | None = None,
) -> tuple[bool, OutputCheckerJudge | None]:
    """Prepare the output checker of a checker problem.

    Returns:
        ``(False, None)`` when the run was already marked failed, otherwise
        ``(True, judge)`` with ``judge`` ``None`` for a problem without a checker.

    Only an output-checker problem loads a validator here: a standard problem's
    profiling is unchanged, and an interactive one keeps its existing path.
    """
    state = dispatch_state or await db.get_custom_validator_dispatch_state("contest", profiling_run.problem_id)
    if not state.is_output_checker:
        return True, None
    try:
        prepared = await prepare_custom_validator(
            domain="contest",
            judgment_id=profiling_run.profiling_run_id,
            problem_id=profiling_run.problem_id,
            db=db,
            dispatch_state=state,
            language_registry=language_registry,
            docker_client=docker_client,
            executor=executor,
        )
    except CustomValidatorUnavailableError as exc:
        await db.set_profiling_failed(
            profiling_run.profiling_run_id,
            f"Output checker unavailable: {exc}",
            compile_log=compile_log,
            attempt_token=attempt_token,
        )
        return False, None
    if prepared is None or not prepared.compile_result.success or prepared.compile_result.artifact_data is None:
        log = prepared.compile_result.compile_log if prepared is not None else ""
        await db.set_profiling_failed(
            profiling_run.profiling_run_id,
            f"Output checker compilation failed: {log}",
            compile_log=compile_log,
            attempt_token=attempt_token,
        )
        return False, None
    hard = hard_limits
    return True, build_checker_judge(
        prepared,
        limits=ProblemLimits(
            time_limit_ms=hard.time_limit_ms,
            memory_limit_kb=hard.memory_limit_kb,
            pids_limit=hard.pids_limit,
            output_limit_in_bytes=hard.output_limit_in_bytes,
            repetitions=repetition_count,
        ),
        user_language_id=profiling_run.language_id,
        pool_manager=pool_manager,
        db=db,
        target="profiling",
        owner_id=profiling_run.profiling_run_id,
        attempt_token=attempt_token,
        on_progress=None,
        docker_client=docker_client,
        executor=executor,
    )


async def run_profiling_case_with_retry(
    *,
    container: CaseContainer,
    profiling_run: QueuedProfilingRun,
    ordinal: int,
    language: LanguageConfig,
    limits: ProblemLimits,
    artifact_data: bytes,
    input_data: bytes,
    expected_output: bytes | None,
    per_run_ceiling_ms: int,
    pool_manager: PoolManager,
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
) -> RepetitionCaseResult:
    """Run one profiling case, retrying it once on a fresh container after a recoverable sandbox failure.

    ``container`` is the holder the caller releases at the end. The retry swaps
    the container inside it -- cleared before the failed one is released, set only
    after the fresh one is acquired -- so whatever the retry raises, including
    cancellation, the caller releases exactly the container still held, once.

    Returns:
        The case result.
    """
    container_id = container.container_id
    if container_id is None:
        raise RuntimeError(f"No profiling container was available for test case {ordinal}")
    try:
        return await _run_repeated_test_case(
            container_id=container_id,
            language=language,
            limits=limits,
            artifact_data=artifact_data,
            input_data=input_data,
            expected_output=expected_output,
            docker_client=docker_client,
            executor=executor,
            per_run_ceiling_ms=per_run_ceiling_ms,
        )
    except IsolateError as exc:
        if not is_recoverable_isolate_runtime_error(exc):
            raise
        logger.warning(
            "Recoverable isolate runtime failure while profiling; "
            "recycling container and retrying current test case once."
        )
        logger.warning(
            json.dumps(
                {
                    "profiling_run_id": profiling_run.profiling_run_id,
                    "problem_id": profiling_run.problem_id,
                    "language_id": profiling_run.language_id,
                    "container_id": container_id[:12],
                    "test_case_ordinal": ordinal,
                    "error": str(exc),
                },
                indent=2,
            )
        )
        container.container_id = None
        with suppress(Exception):
            await pool_manager.release(container_id)
        container.container_id = await pool_manager.acquire(profiling_run.language_id)
        return await _run_repeated_test_case(
            container_id=container.container_id,
            language=language,
            limits=limits,
            artifact_data=artifact_data,
            input_data=input_data,
            expected_output=expected_output,
            docker_client=docker_client,
            executor=executor,
            per_run_ceiling_ms=per_run_ceiling_ms,
        )
