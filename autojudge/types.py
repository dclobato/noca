#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
Shared dataclasses and exception types for the autojudge module.

This module has no internal autojudge dependencies — only shared.enumerations
and stdlib. All other autojudge modules import their types from here instead of
defining their own, avoiding cross-module coupling.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TypedDict

from shared.enumerations import JudgmentStatus, ProblemValidatorType, ProfilingStatus, Verdict
from shared.queue_schema import CustomValidatorValidationJob

# ---------------------------------------------------------------------------
# Runner types (compile and run phases)
# ---------------------------------------------------------------------------


@dataclass
class CompileResult:
    """
    Outcome of the compile phase.

    On success, artifact_data holds the raw bytes of the compiled artifact
    (binary, jar, or source file) ready to be injected into a run container.
    On failure, artifact_data is None and compile_log contains the compiler's
    stderr.
    """

    success: bool
    exit_code: int
    compile_log: str
    artifact_data: bytes | None = None
    wall_time_ms: int | None = None


@dataclass
class RunResult:
    """
    Outcome of running the submission against one test case.

    Produced by run_test_case() and consumed by the worker to persist a
    submission_test_result row and aggregate the final verdict.
    """

    verdict: Verdict

    wall_time_ms: int | None = None
    memory_kb: int | None = None
    output_bytes: int | None = None
    peak_pids: int | None = None
    exit_code: int | None = None
    exit_signal: int | None = None

    stdout_excerpt: bytes = field(default_factory=bytes)
    stderr_excerpt: bytes = field(default_factory=bytes)
    checker_output: str | None = None
    # The complete stdout of a run whose validation was deferred to an output
    # checker (``expected_output=None``); ``None`` on every compared run.
    captured_stdout: bytes | None = None


@dataclass(frozen=True)
class SubmissionSource:
    """Submission payload passed to the compile phase."""

    judgment_id: str
    submission_id: str
    source_code: str


@dataclass(frozen=True)
class ProblemLimits:
    """
    Resource limits for a single problem, adjusted for the language.
    Passed to run_test_case() so it does not need to know about Problem models.

    ``time_limit_ms`` is the limit for *one* repetition of a test case. The
    budget for the whole case is ``case_budget_ms()`` -- the product with
    ``repetitions`` -- and the judge drains that single budget across the
    repetitions rather than enforcing the limit on each one, so a slow
    repetition borrows from a fast one and TLE means the *mean* run exceeded
    the limit.
    """

    time_limit_ms: int
    memory_limit_kb: int
    pids_limit: int
    # Always an integer: both problem tables make the column NOT NULL, so the
    # coalesce(per-language, problem) that produces this value cannot be null.
    # NOCA_JUDGE_OUTPUT_LIMIT_BYTES is a hard global ceiling applied as
    # min(problem_limit, global_limit), never a fallback for a missing value.
    output_limit_in_bytes: int
    repetitions: int = 1


def case_budget_ms(limits: ProblemLimits) -> int:
    """Return the wall-time budget for one whole test case.

    This is the only place the per-run limit is turned into a total. Every
    judging path reaches it through ``_run_repeated_test_case``, and the
    validator environment uses it so a validator still sees the budget it
    always saw.

    Args:
        limits: Effective limits for the submission's language.

    Returns:
        Milliseconds available to all repetitions of one test case together.
    """
    return limits.time_limit_ms * max(1, limits.repetitions)


@dataclass(frozen=True)
class ActiveCustomValidator:
    """Active validator source loaded when a submission reaches dispatch."""

    language_id: str
    source_code: str


@dataclass(frozen=True)
class ActiveOutputChecker:
    """Active output-checker configuration loaded together at dispatch.

    Language and source come from the same active revision.
    """

    language_id: str
    source_code: str


@dataclass(frozen=True)
class CustomValidatorDispatchState:
    """The problem's validation strategy and validator availability at dispatch.

    ``strategy`` is the problem's stored, authoritative value; it is never derived
    from validator source presence, so a standard problem carrying a stale
    validator row dispatches as standard and an interactive problem whose source
    was removed is refused rather than judged by the token comparator.

    ``active`` is the interactive validator revision; ``checker`` the output
    checker's.
    """

    strategy: ProblemValidatorType
    active: ActiveCustomValidator | None
    checker: ActiveOutputChecker | None = None

    @property
    def is_interactive(self) -> bool:
        """Whether this problem is judged by a concurrently-running validator."""
        return self.strategy is ProblemValidatorType.INTERACTIVE

    @property
    def is_output_checker(self) -> bool:
        """Whether this problem is judged by a post-execution output checker."""
        return self.strategy is ProblemValidatorType.OUTPUT_CHECKER


@dataclass(frozen=True)
class IsolateMeta:
    """Parsed contents of the isolate meta file."""

    status: str | None
    exit_code: int | None
    exit_signal: int | None
    wall_time_ms: int | None
    cpu_time_ms: int | None
    memory_kb: int | None
    peak_pids: int | None = None
    cg_oom_killed: bool = False


class IsolateError(RuntimeError):
    """Raised when isolate itself fails or its meta file is unusable."""


class RecoverableIsolateError(IsolateError):
    """A sandbox failure known to be transient: the case is retried once on a fresh container.

    Raised when a run that must hand its complete output to an output checker
    cannot read that output back. Staging an empty ``contestant.out`` instead
    would let the checker judge output the contestant never produced.
    """


class JobNotDispatchable(LookupError):
    """Raised when a dequeued job's database row is already in a terminal state.

    A ``LookupError`` so ``dispatch_job`` treats it as "this job cannot be
    processed" and cleans up, but a distinct type so the web-submission path
    does not mistake it for "not a web submission" and retry the id against the
    Arena domain.
    """


class JobIdentityNotFound(LookupError):
    """Raised only when a dequeued id does not exist in the requested domain."""


class JudgmentOwnershipLost(RuntimeError):
    """Raised when this attempt no longer holds the judgment's claim.

    A reaper requeue can hand a judgment to a replacement attempt while the
    original one is still running, and the replacement's dispatch overwrites the
    claim. From that moment the older attempt must not write anything: its
    results, verdict, and even its failures belong to work another attempt has
    taken over.

    This is not a fault, so ``dispatch_job`` aborts the attempt quietly instead
    of persisting a terminal ``FAILED`` — stamping one would bury the verdict the
    new owner is about to produce.
    """


@dataclass(frozen=True)
class QueueEntry:
    """How the job of one dispatch reached the queue, read from its Valkey hash.

    Attributes:
        requeued_at: When the reaper last put the job back in the queue, or
            ``None`` when it is still waiting since its creation.
        requeue_count: Reaper requeues so far.
    """

    requeued_at: datetime | None = None
    requeue_count: int = 0


# ---------------------------------------------------------------------------
# Worker types (job processing)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RepetitionCaseResult:
    """Aggregated result for one test case across all configured repetitions.

    ``runs`` counts the program executions actually performed: it is smaller
    than the configured repetitions when a run fails or the shared budget runs
    out first.
    """

    verdict: Verdict
    total_wall_time_ms: int | None
    peak_memory_kb: int | None
    peak_output_bytes: int | None
    peak_pids: int | None
    exit_code: int | None
    exit_signal: int | None
    stdout_excerpt: bytes
    stderr_excerpt: bytes
    runs: int = 0
    # The last repetition's complete stdout when validation was deferred to an
    # output checker; only that repetition's output is ever checked.
    captured_stdout: bytes | None = None


# ---------------------------------------------------------------------------
# Database access types
# ---------------------------------------------------------------------------


class _JudgmentState(TypedDict):
    """Internal state snapshot used by judgment transition methods."""

    submission_id: str
    status: JudgmentStatus | None
    autojudge_verdict: Verdict | None


@dataclass(frozen=True)
class QueuedSubmission:
    """Submission payload loaded from the database for judging."""

    judgment_id: str
    submission_id: str
    contest_id: str
    contest_start_time: datetime
    problem_id: str
    team_id: str
    language_id: str
    source_code: str
    autojudge_only: bool
    accept_pe: bool
    stop_updating_scoreboard: int
    is_rejudge: bool = False


@dataclass(frozen=True)
class QueuedProfilingRun:
    """Profiling run payload loaded from the database."""

    profiling_run_id: str
    contest_id: str
    problem_id: str
    language_id: str
    source_code: str
    safety_factor: float


@dataclass(frozen=True)
class QueuedSolutionTestRun:
    """Non-scoring solution-test run payload loaded from the database."""

    solution_test_run_id: str
    contest_id: str
    problem_id: str
    language_id: str
    source_code: str


@dataclass(frozen=True)
class QueuedArenaSubmission:
    """Arena submission payload loaded from the database for judging.

    It carries no test cases: the job reads them as a snapshot after its claim.
    """

    judgment_id: str
    submission_id: str
    user_id: str
    problem_id: str
    problem_number: int
    problem_title: str
    language_id: str
    source_code: str
    limits: ProblemLimits


@dataclass(frozen=True)
class ArenaSubmissionRecoveryIdentity:
    """Lightweight Arena identity used to rebuild queue state safely."""

    judgment_id: str
    submission_id: str
    user_id: str
    problem_id: str
    language_id: str


@dataclass(frozen=True)
class RecoverableSubmissionJob:
    """A non-terminal submission judgment that can be re-enqueued at startup."""

    status: JudgmentStatus
    payload: QueuedSubmission


@dataclass(frozen=True)
class RecoverableProfilingJob:
    """A non-terminal profiling run that can be re-enqueued at startup."""

    status: ProfilingStatus
    payload: QueuedProfilingRun


@dataclass(frozen=True)
class RecoverableSolutionTestJob:
    """A non-terminal solution-test run that can be re-enqueued at startup."""

    status: JudgmentStatus
    payload: QueuedSolutionTestRun


@dataclass(frozen=True)
class RecoverableArenaSubmissionJob:
    """A non-terminal Arena submission judgment that can be re-enqueued."""

    status: JudgmentStatus
    payload: ArenaSubmissionRecoveryIdentity | QueuedArenaSubmission


@dataclass(frozen=True)
class RecoverableCustomValidatorJob:
    """Committed pending validator candidate that must exist in Valkey."""

    status: str
    payload: CustomValidatorValidationJob


@dataclass(frozen=True)
class ProfilingObservedLimits:
    """Observed resource peaks after applying the safety factor."""

    time_limit_ms: int
    memory_limit_kb: int
    pids_limit: int
    output_limit_in_bytes: int
