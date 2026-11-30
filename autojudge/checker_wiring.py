#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Glue the judging loops share to run a case through the output checker (#381).

Kept apart from :mod:`autojudge.checker_case` because building the checker
environment reuses the interactive validator's limit variables, whose module
imports the checker types.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from typing import Any

import docker

from autojudge.checker_case import (
    CheckedCase,
    OutputCheckerJudge,
    PreparedOutputChecker,
    Progress,
)
from autojudge.config import settings
from autojudge.custom_validator_submission import build_validator_environment
from autojudge.pool import PoolManager
from autojudge.standard_case_attempts import StandardCaseAttempt
from autojudge.testcase_snapshot import SnapshotCase
from autojudge.types import ProblemLimits, RepetitionCaseResult
from shared.enumerations import CaseFailureReason, Verdict


def build_checker_judge(
    prepared: object,
    *,
    limits: ProblemLimits,
    user_language_id: str,
    pool_manager: PoolManager,
    db: Any,
    target: str,
    owner_id: str,
    attempt_token: str | None,
    on_progress: Progress | None,
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
) -> OutputCheckerJudge | None:
    """Return the job's checker judge, or ``None`` when the problem has no output checker.

    Args:
        prepared: What ``prepare_custom_validator`` returned for the job.
        limits: Effective limits of the judged program's language.
        user_language_id: Registry ID of the judged program's language.
        pool_manager: Pool the checker container is acquired from.
        db: The worker's database access; its claim-fenced
            ``record_output_checker_attempt`` is bound only for a checker problem.
        target: The attempt owner family (``contest``, ``arena``, ``solution_test``
            or ``profiling``).
        owner_id: The owning judgment or run.
        attempt_token: This dispatch's claim.
        on_progress: Renews the job's queue ownership before every attempt.
        docker_client: Synchronous Docker client.
        executor: ThreadPoolExecutor for Docker SDK calls.
    """
    if not isinstance(prepared, PreparedOutputChecker):
        return None
    return OutputCheckerJudge(
        checker=prepared,
        environment=build_validator_environment(limits=limits, user_language_id=user_language_id),
        pool_manager=pool_manager,
        record_attempt=partial(
            db.record_output_checker_attempt, target=target, owner_id=owner_id, attempt_token=attempt_token
        ),
        on_progress=on_progress,
        docker_client=docker_client,
        executor=executor,
        watchdog_seconds=settings.CUSTOM_VALIDATOR_WATCHDOG_SECONDS,
    )


async def check_repeated_case(
    judge: OutputCheckerJudge | None, case: SnapshotCase, result: RepetitionCaseResult
) -> CheckedCase | None:
    """Check a case whose every repetition ran cleanly; ``None`` when the checker must not run.

    The checker never runs without a judge (standard problem) or after a
    contestant failure (CE never gets here; TLE, MLE, OLE and RE keep their own
    verdict), and only the last repetition's output reaches it.

    Raises:
        RuntimeError: If a clean deferred run carries no captured output -- a
            runner bug that must not stage an empty ``contestant.out``.
    """
    if judge is None or result.verdict is not Verdict.AC:
        return None
    if result.captured_stdout is None:
        raise RuntimeError(f"Test case {case.ordinal} ran cleanly but its output was not captured for the checker")
    return await judge.check(case, result.captured_stdout)


def case_verdict(result: RepetitionCaseResult, checked: CheckedCase | None) -> Verdict | None:
    """Return the case's verdict: the checker's when it ran, ``None`` after its internal failure."""
    return checked.verdict if checked is not None else result.verdict


def checked_case_attempt(
    attempt: StandardCaseAttempt | None, checked: CheckedCase | None
) -> StandardCaseAttempt | None:
    """Return the case's dispatch-history row carrying the checker's outcome.

    A checker verdict replaces the pending ``AC`` of the clean run; an internal
    checker failure keeps the contestant's measurements with no verdict and the
    ``internal_error`` reason ("it ended the dispatch").
    """
    if attempt is None or checked is None or attempt.result is None:
        return attempt
    if checked.verdict is None:
        return replace(attempt, failure_reason=CaseFailureReason.INTERNAL_ERROR)
    return replace(attempt, result=replace(attempt.result, verdict=checked.verdict))
