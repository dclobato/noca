#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Value objects and pure rules of the judge diagnostics read model.

Kept apart from the queries in :mod:`shared.services.judge_diagnostics_view`
so the progress and transcript rules can be tested without a database. A missing
value stays ``None``; the pages print "Not available", never zero or an estimate.
Interactive-only measures (bridge counters, phases, transcripts) are "Not
applicable" for standard judgments.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from shared.enumerations import (
    TERMINAL_JUDGMENT_STATUSES,
    CaseFailureReason,
    DispatchState,
    JudgeMode,
    JudgmentStatus,
    Verdict,
)


@dataclass(frozen=True)
class DispatchProgress:
    """What the case rows of one dispatch establish about its progress.

    Attributes:
        completed: Ordinals with a decisive outcome: a verdict, a second
            attempt (whose missing verdict means the validator failed twice or
            the sandbox failed again), or an internal judge error.
        retry_pending: Ordinals whose only row is a retryable first attempt
            without a verdict, so the retry was not recorded.
        last_ordinal: Highest ordinal with any row, or ``None``.
        stopped: Whether the last decisive case ended the loop (anything but AC).
        note: Plain-language reading of the above for the page.
    """

    completed: int
    retry_pending: int
    last_ordinal: int | None
    stopped: bool
    note: str


@dataclass(frozen=True)
class DispatchView:
    """One dispatch of the judgment, with the measures its timestamps support.

    ``is_current`` marks the dispatch whose attempt token is the judgment's
    current claim. It is the only dispatch that may be running or have produced
    the result; a newer row is not enough, because a successor attempt that
    crashed before recording its dispatch has no row at all.
    """

    id: str
    number: int
    judge_mode: str
    state: str
    end_reason: str | None
    worker_id: str | None
    requeue_count: int
    queued_at: datetime
    queued_at_source: str
    dispatched_at: datetime
    finished_at: datetime | None
    queue_seconds: float
    duration_seconds: float | None
    elapsed_seconds: float | None
    progress: DispatchProgress
    is_current: bool

    @property
    def is_interactive(self) -> bool:
        """Return whether this dispatch ran the interactive pipeline."""
        return self.judge_mode == JudgeMode.INTERACTIVE.value

    @property
    def is_active(self) -> bool:
        """Return whether the dispatch is recorded as running and still owns the judgment."""
        return self.state == DispatchState.ACTIVE.value and self.is_current

    @property
    def lost_claim_unrecorded(self) -> bool:
        """Return whether the row still reads ``active`` although another attempt holds the claim."""
        return self.state == DispatchState.ACTIVE.value and not self.is_current


@dataclass(frozen=True)
class RetainedTranscriptNotice:
    """Which single case attempt still has its conversation stored.

    The retained rows carry no dispatch id, so the notice names the case and
    attempt numbers only and never points at a row of the case table.
    """

    ordinal: int | None
    attempt_numbers: tuple[int, ...]
    captured: bool
    truncated: bool


@dataclass(frozen=True)
class JudgmentDiagnostics:
    """Summary of one judgment's diagnostics history for the admin pages.

    ``interactive`` comes from the problem's immutable validator type, so it is
    known even for a judgment with no recorded dispatch.
    """

    judgment_id: str
    interactive: bool
    status: str
    provisional: bool
    legacy: bool
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    total_seconds: float | None
    total_elapsed_seconds: float | None
    last_execution_seconds: float | None
    max_wall_time_ms: int | None
    total_cases: int
    dispatches: tuple[DispatchView, ...]
    transcript: RetainedTranscriptNotice | None

    @property
    def current(self) -> DispatchView | None:
        """Return the dispatch of the judgment's current attempt, or ``None`` when it has no row.

        No row means the current attempt crashed between claiming the judgment
        and recording its dispatch, or the judgment predates the history. Its
        measures are then unavailable, and no earlier dispatch is credited with
        its result.
        """
        return next((dispatch for dispatch in self.dispatches if dispatch.is_current), None)

    @property
    def current_unrecorded(self) -> bool:
        """Return whether some history exists but the current attempt has none."""
        return bool(self.dispatches) and self.current is None


@dataclass(frozen=True)
class ReaperRequeueSummary:
    """Reaper requeue count of one judgment, as the admin submission lists show it (#348).

    Attributes:
        count: Largest ``requeue_count`` among the judgment's dispatches, or
            ``None`` when no history supports a number ("Not available").
        provisional: Whether the judgment is still running, so the count may
            still grow. It can lag by one: a requeued job waiting in the queue
            has no new dispatch row yet.
    """

    count: int | None
    provisional: bool


def reaper_requeue_summary(max_requeue_count: int | None, status: str | None) -> ReaperRequeueSummary:
    """Apply the list rule to a judgment's largest dispatch ``requeue_count``.

    The count is the maximum, not the newest dispatch's value, because a
    reconciled job whose queue hash was lost restarts the count at zero. A
    judgment with dispatches gets that maximum, provisional until its status is
    terminal. Without dispatches, a ``QUEUED`` judgment was never dispatched,
    so it has 0 requeues so far; any other judgment predates the history (or
    its dispatch row was never opened), so the count is not available. It is
    never estimated from timestamps.

    Args:
        max_requeue_count: ``MAX(requeue_count)`` of the judgment's dispatches,
            or ``None`` when it has none.
        status: The judgment's ``JudgmentStatus`` value, or ``None`` when the
            row has no judgment.

    Returns:
        The summary the list cell renders.
    """
    provisional = status is not None and status not in TERMINAL_JUDGMENT_STATUSES
    if max_requeue_count is not None:
        return ReaperRequeueSummary(count=max_requeue_count, provisional=provisional)
    if status == JudgmentStatus.QUEUED.value:
        return ReaperRequeueSummary(count=0, provisional=True)
    return ReaperRequeueSummary(count=None, provisional=False)


NOT_AVAILABLE_REQUEUES = ReaperRequeueSummary(count=None, provisional=False)
"""Summary for a list row without a judgment or without history."""


def as_utc(value: datetime | None) -> datetime | None:
    """Treat naive timestamps (SQLite) as UTC so arithmetic and zones are consistent."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def seconds_between(start: datetime | None, end: datetime | None) -> float | None:
    """Return ``end - start`` in seconds, or ``None`` when either is unknown."""
    if start is None or end is None:
        return None
    return (end - start).total_seconds()


def dispatch_progress(
    rows: Sequence[tuple[int, int, Verdict | str | None, str | None]], *, state: str, total_cases: int
) -> DispatchProgress:
    """Read what a dispatch's case rows establish, without inventing started cases.

    A first attempt without a verdict awaits its retry only when its failure is
    retryable: an unclean validator exit (no ``failure_reason``) or a
    recoverable sandbox failure. An ``internal_error`` ended the dispatch, so it
    is decisive and stops the loop.

    Args:
        rows: ``(ordinal, attempt_number, verdict, failure_reason)`` of every
            case row of the dispatch.
        state: The dispatch state.
        total_cases: The problem's current number of test cases.

    Returns:
        The completed and pending counts with a note for the page.
    """
    verdicts: dict[int, Verdict | str | None] = {}
    internal_errors: set[int] = set()
    first_without_verdict: set[int] = set()
    for ordinal, attempt_number, verdict, failure_reason in rows:
        internal_error = failure_reason == CaseFailureReason.INTERNAL_ERROR.value
        if verdict is not None or attempt_number == 2 or internal_error:
            verdicts[ordinal] = verdict
            if internal_error:
                internal_errors.add(ordinal)
            first_without_verdict.discard(ordinal)
        elif ordinal not in verdicts:
            first_without_verdict.add(ordinal)
    completed = len(verdicts)
    last_ordinal = max((row[0] for row in rows), default=None)
    last_decisive = verdicts[max(verdicts)] if verdicts else None
    stopped = bool(verdicts) and last_decisive != Verdict.AC
    active = state == DispatchState.ACTIVE.value
    if first_without_verdict:
        pending = min(first_without_verdict)
        note = (
            f"Case {pending} failed its first attempt; its retry is pending."
            if active
            else f"Case {pending} failed its first attempt; no retry was recorded."
        )
    elif stopped and max(verdicts) in internal_errors:
        note = f"Stopped at case {max(verdicts)}: internal judge error."
    elif stopped:
        note = f"Stopped at case {max(verdicts)}." + (" Finishing; result not yet saved." if active else "")
    elif total_cases and completed >= total_cases:
        note = "Every current test case has a recorded result." + (
            " Finishing; result not yet saved." if active else ""
        )
    elif active:
        note = "Running. Case starts are not recorded; the next case may be in progress."
    elif state == DispatchState.ABANDONED.value:
        note = "Abandoned. Case starts are not recorded; the next case may have been running when it stopped."
    else:
        note = "Ended before every case had a recorded result."
    return DispatchProgress(completed, len(first_without_verdict), last_ordinal, stopped, note)


def retained_transcript_notice(rows: Sequence[Mapping[Any, Any]]) -> RetainedTranscriptNotice | None:
    """Describe the conversation the judgment still keeps, from its retained attempt rows.

    Args:
        rows: The judgment's interactive attempt rows (one case, one or two attempts).

    Returns:
        The notice, or ``None`` when no attempt row is retained.
    """
    if not rows:
        return None
    transcripts = [row["transcript"] for row in rows if row["transcript"]]
    return RetainedTranscriptNotice(
        ordinal=rows[0]["test_case_ordinal"],
        attempt_numbers=tuple(sorted(int(row["attempt_number"]) for row in rows)),
        captured=bool(transcripts),
        truncated=any(bool(transcript.get("truncated")) for transcript in transcripts),
    )
