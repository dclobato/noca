#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Read output-checker attempt rows for the pages that show them (#15).

A judgment, solution test or profiling run keeps the checker attempts of its
last checked case only, at most two rows (#8). The autojudge clears them only
when the checker runs again, so after a contestant failure on a later case (a
TLE, say) the rows still describe the previous, usually accepted, case. Every
reader therefore matches an attempt to the case the run stopped on before it
calls it that case's feedback.

Two audiences read these rows (``OUTPUT_CHECKER_VALIDATOR.md``, "Diagnostic
visibility"):

* the submitter, and viewers with the same standing, get only the clean
  feedback of the stopping case: its latest attempt, when the checker exited
  0, 1 or 2 -- stdout as "Validation result", stderr as "Validation errors";
* staff get every retained attempt with exit data, measurements and the typed
  failure reason.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import OutputCheckerFailureReason, Verdict
from shared.signal_names import describe_signal

#: Staff-facing wording of each typed failure reason.
FAILURE_REASON_LABELS: dict[str, str] = {
    OutputCheckerFailureReason.STAGING.value: "Checker inputs could not be staged",
    OutputCheckerFailureReason.CONTRACT_EXIT.value: "Contract error (exit code 3)",
    OutputCheckerFailureReason.UNDOCUMENTED_EXIT.value: "Undocumented exit code",
    OutputCheckerFailureReason.SIGNAL.value: "Killed by a signal",
    OutputCheckerFailureReason.WATCHDOG.value: "Stopped by the watchdog",
    OutputCheckerFailureReason.STARTUP.value: "Checker could not start",
    OutputCheckerFailureReason.COMMUNICATION.value: "Worker stream failure",
    OutputCheckerFailureReason.OPERATIONAL.value: "Worker failure",
}

#: The generic text a submitter sees when the checker failed internally.
INTERNAL_JUDGING_FAILURE_MESSAGE = (
    "An internal judging error stopped this submission from being judged. No verdict has been assigned."
)


@dataclass(frozen=True, slots=True)
class CheckerAttemptView:
    """One retained checker attempt, ready to render.

    Attributes:
        test_case_ordinal: 1-based ordinal of the checked case.
        attempt_number: ``1``, or ``2`` for the single retry.
        exit_code: Checker exit code, or ``None`` without a clean exit.
        exit_signal: Signal that killed the checker, or ``None``.
        wall_time_ms: Checker wall time, when measured.
        memory_kb: Checker memory, when measured.
        stdout_bytes: Total stdout bytes, beyond the retained excerpt too.
        stdout_excerpt: Retained stdout (first 256 KiB).
        stdout_truncated: Whether stdout exceeded the retained excerpt.
        stderr_excerpt: Retained stderr (first 16 KiB; truncation is not recorded).
        checker_verdict: ``AC``, ``WA`` or ``PE`` from a clean exit, else ``None``.
        failure_reason: Typed failure reason value, else ``None``.
    """

    test_case_ordinal: int
    attempt_number: int
    exit_code: int | None
    exit_signal: int | None
    wall_time_ms: int | None
    memory_kb: int | None
    stdout_bytes: int | None
    stdout_excerpt: str
    stdout_truncated: bool
    stderr_excerpt: str
    checker_verdict: str | None
    failure_reason: str | None

    @property
    def is_clean(self) -> bool:
        """Whether the checker exited 0, 1 or 2 and so decided a verdict."""
        return self.checker_verdict is not None

    @property
    def signal_description(self) -> str | None:
        """Human-readable name of the killing signal, if any."""
        return describe_signal(self.exit_signal) if self.exit_signal is not None else None

    @property
    def failure_label(self) -> str | None:
        """Staff-facing wording of the failure reason, if any."""
        if self.failure_reason is None:
            return None
        return FAILURE_REASON_LABELS.get(self.failure_reason, self.failure_reason)


def stopping_case_ordinal(results: Iterable[tuple[int, str | None]]) -> int | None:
    """Return the ordinal of the case a run stopped on.

    That is the case whose result is not ``AC`` -- a failing verdict, or no
    verdict because the checker failed internally. Traversal stops there, so
    the first such case wins. A run whose every result is ``AC`` stopped on its
    highest executed case.

    Args:
        results: ``(ordinal, verdict)`` pairs of the run's per-case results; the
            verdict is ``None`` for an internal checker failure.

    Returns:
        int | None: The ordinal, or ``None`` when the run has no results.
    """
    pairs = sorted(results)
    if not pairs:
        return None
    for ordinal, verdict in pairs:
        if verdict != Verdict.AC.value:
            return ordinal
    return pairs[-1][0]


def case_attempts(attempts: Sequence[CheckerAttemptView], ordinal: int | None) -> list[CheckerAttemptView]:
    """Return the attempts that checked case ``ordinal``, in attempt order.

    Args:
        attempts: Retained attempts of one run.
        ordinal: The case of interest; ``None`` matches nothing.

    Returns:
        list[CheckerAttemptView]: The matching attempts, possibly empty.
    """
    if ordinal is None:
        return []
    return sorted(
        (attempt for attempt in attempts if attempt.test_case_ordinal == ordinal),
        key=lambda attempt: attempt.attempt_number,
    )


def clean_feedback(attempts: Sequence[CheckerAttemptView], ordinal: int | None) -> CheckerAttemptView | None:
    """Return the submitter-visible feedback of case ``ordinal``.

    Only the latest attempt counts: when attempt 1 crashed and attempt 2
    judged, the submitter sees attempt 2 alone. A latest attempt that failed
    internally gives no feedback. A final ``AC`` attempt is feedback too.

    Args:
        attempts: Retained attempts of one run.
        ordinal: The run's stopping case.

    Returns:
        CheckerAttemptView | None: The clean latest attempt, or ``None``.
    """
    matching = case_attempts(attempts, ordinal)
    if not matching or not matching[-1].is_clean:
        return None
    return matching[-1]


async def load_checker_attempts(
    session: AsyncSession, table: Table, owner_column: str, owner_id: str
) -> list[CheckerAttemptView]:
    """Load one run's retained checker attempts from any of the four tables.

    Args:
        session: Open database session.
        table: The attempt table (Contest, Arena, solution test or profiling).
        owner_column: Its column naming the owning judgment or run.
        owner_id: The owner's id.

    Returns:
        list[CheckerAttemptView]: The attempts, by case and attempt number.
    """
    rows = await session.execute(
        select(table)
        .where(table.c[owner_column] == owner_id)
        .order_by(table.c.test_case_ordinal, table.c.attempt_number)
    )
    return [
        CheckerAttemptView(
            test_case_ordinal=row.test_case_ordinal,
            attempt_number=row.attempt_number,
            exit_code=row.exit_code,
            exit_signal=row.exit_signal,
            wall_time_ms=row.wall_time_ms,
            memory_kb=row.memory_kb,
            stdout_bytes=row.stdout_bytes,
            stdout_excerpt=row.stdout_excerpt or "",
            stdout_truncated=bool(row.stdout_truncated),
            stderr_excerpt=row.stderr_excerpt or "",
            checker_verdict=row.checker_verdict,
            failure_reason=row.failure_reason,
        )
        for row in rows
    ]
