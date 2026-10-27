#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run one standard-judge test case, its single sandbox retry, and its diagnostics.

The Contest, Arena and solution-test loops share this step. It renews the
job's queue ownership before every attempt (#349), times each attempt for the
diagnostics history (#347), and owns the one retry after a recoverable isolate
failure, including the container swap that retry needs.

Granularity of the history: one ``judge_case_attempts`` row per execution
attempt of a case. Configured program repetitions run inside one attempt
(``repetitions_run``); attempt 2 exists only after a recoverable sandbox
failure; re-running the whole judgment is a new dispatch.

The module never imports ``autojudge.submission_job`` or ``autojudge.db``: the
repetition runner and the row writer are passed in, which keeps the dependency
one-way.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from autojudge.interactive_metrics import elapsed_ms
from autojudge.runtime_utils import is_recoverable_isolate_runtime_error
from autojudge.types import IsolateError, JudgmentOwnershipLost, RepetitionCaseResult
from shared.enumerations import CaseFailureReason

if TYPE_CHECKING:
    from autojudge.pool import PoolManager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StandardCaseAttempt:
    """One execution attempt of a standard test case, as the history records it.

    Attributes:
        dispatch_id: The ``judge_dispatches`` row of this attempt's dispatch.
        ordinal: 1-based test-case ordinal.
        attempt_number: 1, or 2 for the retry after a recoverable sandbox failure.
        started_at: Wall-clock start, just before the first repetition ran.
        finished_at: Wall-clock end, when the repetitions returned or raised.
        duration_ms: Monotonic duration across every repetition of the attempt;
            it excludes the database write.
        result: The aggregated repetitions, or ``None`` when the attempt raised.
        failure_reason: Why an attempt that raised has no verdict.
    """

    dispatch_id: str
    ordinal: int
    attempt_number: int
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    result: RepetitionCaseResult | None
    failure_reason: CaseFailureReason | None = None


@dataclass
class CaseContainer:
    """The judging container a loop and this helper share.

    The helper swaps ``container_id`` when it retries a case; the loop reads it
    for the next case and releases whatever it holds at the end. It is ``None``
    exactly when no container is held, so nothing is released twice.
    """

    pool_manager: PoolManager
    language_id: str
    container_id: str | None = None


@dataclass(frozen=True)
class StandardCaseOutcome:
    """The case result, plus the attempt to record with the loop's result row.

    ``attempt`` is ``None`` when no history is being recorded.
    """

    result: RepetitionCaseResult
    attempt: StandardCaseAttempt | None


class RunRepetitions(Protocol):
    """Runs every repetition of one case in a container (a ``partial`` of the loop's runner)."""

    def __call__(self, *, container_id: str) -> Awaitable[RepetitionCaseResult]:
        """Run the case's repetitions in ``container_id``."""
        ...


RecordAttempt = Callable[[StandardCaseAttempt], Awaitable[None]]
Progress = Callable[[], Awaitable[None]]


async def run_standard_case(
    *,
    ordinal: int,
    container: CaseContainer,
    run_repetitions: RunRepetitions,
    dispatch_id: str | None,
    record_attempt: RecordAttempt | None,
    on_progress: Progress | None,
    log_label: str,
    log_context: dict[str, Any],
) -> StandardCaseOutcome:
    """Run one test case, retrying it once after a recoverable isolate failure.

    An attempt that raises is recorded (and committed) before the exception is
    acted on: a recoverable failure's row exists before its container is
    recycled. When recording itself fails, ownership loss wins: a
    ``JudgmentOwnershipLost`` propagates, chained from the execution error, so
    the attempt persists no FAILED; any other recording error is logged and the
    execution error is re-raised unchanged. Cancellation records nothing.

    Args:
        ordinal: 1-based test-case ordinal.
        container: Shared container holder; must hold a container on entry.
        run_repetitions: Runs every repetition of the case in the given container.
        dispatch_id: The dispatch to record attempts under, or ``None``.
        record_attempt: Standalone, claim-fenced writer for attempts that raised.
        on_progress: Renews the job's queue ownership; called before every attempt.
        log_label: What is being judged, for the retry warning.
        log_context: Identifiers logged with the retry warning.

    Returns:
        The case result and the attempt to record with the loop's result row.

    Raises:
        JudgmentOwnershipLost: If the claim was lost while renewing or recording.
    """
    for attempt_number in (1, 2):
        if on_progress is not None:
            await on_progress()
        started_at = datetime.now(UTC)
        started = time.monotonic()
        try:
            if container.container_id is None:
                raise RuntimeError(f"No judging container was available for test case {ordinal}")
            result = await run_repetitions(container_id=container.container_id)
        except IsolateError as exc:
            if attempt_number == 1 and is_recoverable_isolate_runtime_error(exc):
                await _record_failure(
                    record_attempt,
                    _attempt(
                        dispatch_id, ordinal, attempt_number, started_at, started, CaseFailureReason.ISOLATE_RUNTIME
                    ),
                    original=None,
                )
                _log_retry(log_label, log_context, container, ordinal, exc)
                await _swap_container(container)
                continue
            await _record_failure(
                record_attempt,
                _attempt(dispatch_id, ordinal, attempt_number, started_at, started, CaseFailureReason.INTERNAL_ERROR),
                original=exc,
            )
            raise
        except Exception as exc:
            await _record_failure(
                record_attempt,
                _attempt(dispatch_id, ordinal, attempt_number, started_at, started, CaseFailureReason.INTERNAL_ERROR),
                original=exc,
            )
            raise
        attempt = None
        if dispatch_id is not None:
            attempt = StandardCaseAttempt(
                dispatch_id=dispatch_id,
                ordinal=ordinal,
                attempt_number=attempt_number,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                duration_ms=elapsed_ms(started),
                result=result,
            )
        return StandardCaseOutcome(result=result, attempt=attempt)
    raise AssertionError("unreachable: attempt 2 either returns or raises")


def _attempt(
    dispatch_id: str | None,
    ordinal: int,
    attempt_number: int,
    started_at: datetime,
    started: float,
    reason: CaseFailureReason,
) -> StandardCaseAttempt | None:
    """Build the row of an attempt that raised, or ``None`` when nothing is recorded."""
    if dispatch_id is None:
        return None
    return StandardCaseAttempt(
        dispatch_id=dispatch_id,
        ordinal=ordinal,
        attempt_number=attempt_number,
        started_at=started_at,
        finished_at=datetime.now(UTC),
        duration_ms=elapsed_ms(started),
        result=None,
        failure_reason=reason,
    )


async def _record_failure(
    record_attempt: RecordAttempt | None,
    attempt: StandardCaseAttempt | None,
    *,
    original: BaseException | None,
) -> None:
    """Record an attempt that raised, letting only an ownership loss take precedence."""
    if record_attempt is None or attempt is None:
        return
    try:
        await record_attempt(attempt)
    except JudgmentOwnershipLost as lost:
        if original is not None:
            raise lost from original
        raise
    except Exception:
        logger.exception(
            "Could not record the diagnostics of test case %s, attempt %s", attempt.ordinal, attempt.attempt_number
        )


def _log_retry(
    log_label: str, log_context: dict[str, Any], container: CaseContainer, ordinal: int, exc: Exception
) -> None:
    """Log the recoverable sandbox failure that triggers the retry."""
    logger.warning(
        f"Recoverable isolate runtime failure while {log_label}; "
        "recycling container and retrying current test case once."
    )
    logger.warning(
        json.dumps(
            {
                **log_context,
                "container_id": container.container_id[:12] if container.container_id else None,
                "test_case_ordinal": ordinal,
                "error": str(exc),
            },
            indent=2,
        )
    )


async def _swap_container(container: CaseContainer) -> None:
    """Release the failed container and acquire a fresh one for the retry.

    The holder is cleared before the release and set only after a successful
    acquire, so a failed or cancelled acquire leaves nothing to release twice.
    """
    bad_container_id = container.container_id
    container.container_id = None
    if bad_container_id is not None:
        with suppress(Exception):
            await container.pool_manager.release(bad_container_id)
    container.container_id = await container.pool_manager.acquire(container.language_id)
