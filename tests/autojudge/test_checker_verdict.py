#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker exit classification and environment (#381)."""

from __future__ import annotations

import signal

import pytest

from autojudge.checker_verdict import CheckerOutcomeKind, classify_checker_exit
from autojudge.custom_validator_submission import build_validator_environment
from autojudge.types import IsolateMeta, ProblemLimits
from shared.enumerations import OutputCheckerFailureReason, Verdict


def _meta(*, exit_code: int | None = 0, exit_signal: int | None = None) -> IsolateMeta:
    return IsolateMeta(
        status=None, exit_code=exit_code, exit_signal=exit_signal, wall_time_ms=5, cpu_time_ms=4, memory_kb=900
    )


@pytest.mark.parametrize(("code", "verdict"), [(0, Verdict.AC), (1, Verdict.WA), (2, Verdict.PE)])
def test_exit_codes_0_1_2_are_the_checker_verdicts(code: int, verdict: Verdict) -> None:
    outcome = classify_checker_exit(_meta(exit_code=code), stream_failed=False)

    assert (outcome.kind, outcome.verdict, outcome.failure_reason) == (CheckerOutcomeKind.VERDICT, verdict, None)
    assert not outcome.retryable


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (3, OutputCheckerFailureReason.CONTRACT_EXIT),
        (4, OutputCheckerFailureReason.UNDOCUMENTED_EXIT),
        (42, OutputCheckerFailureReason.UNDOCUMENTED_EXIT),
        (255, OutputCheckerFailureReason.UNDOCUMENTED_EXIT),
    ],
)
def test_code_3_and_other_clean_codes_carry_no_verdict_and_no_retry(
    code: int, reason: OutputCheckerFailureReason
) -> None:
    outcome = classify_checker_exit(_meta(exit_code=code), stream_failed=False)

    assert (outcome.kind, outcome.verdict, outcome.failure_reason) == (CheckerOutcomeKind.CONTRACT, None, reason)
    assert not outcome.retryable


@pytest.mark.parametrize("sig", [signal.SIGSEGV, signal.SIGABRT, signal.SIGFPE])
def test_a_signal_is_a_retryable_checker_crash(sig: int) -> None:
    outcome = classify_checker_exit(_meta(exit_code=None, exit_signal=sig), stream_failed=False)

    assert (outcome.kind, outcome.failure_reason) == (CheckerOutcomeKind.CRASH, OutputCheckerFailureReason.SIGNAL)
    assert outcome.retryable


def test_sigkill_comes_from_outside_isolate_and_is_the_workers_fault() -> None:
    outcome = classify_checker_exit(_meta(exit_code=None, exit_signal=signal.SIGKILL), stream_failed=False)

    assert (outcome.kind, outcome.failure_reason) == (CheckerOutcomeKind.LOCAL, OutputCheckerFailureReason.OPERATIONAL)
    assert outcome.retryable


def test_no_exit_status_is_a_startup_crash() -> None:
    outcome = classify_checker_exit(_meta(exit_code=None), stream_failed=False)

    assert (outcome.kind, outcome.failure_reason) == (CheckerOutcomeKind.CRASH, OutputCheckerFailureReason.STARTUP)


@pytest.mark.parametrize(("meta", "stream_failed"), [(None, False), (_meta(exit_code=0), True)])
def test_missing_metadata_or_a_broken_stream_never_yields_a_verdict(
    meta: IsolateMeta | None, stream_failed: bool
) -> None:
    outcome = classify_checker_exit(meta, stream_failed=stream_failed)

    assert outcome.verdict is None
    assert (outcome.kind, outcome.failure_reason) == (
        CheckerOutcomeKind.LOCAL,
        OutputCheckerFailureReason.COMMUNICATION,
    )


_LIMITS = ProblemLimits(
    time_limit_ms=1000, memory_limit_kb=262144, pids_limit=8, output_limit_in_bytes=1024, repetitions=3
)


def test_the_environment_contains_only_the_seven_limit_metadata_values() -> None:
    environment = build_validator_environment(
        limits=_LIMITS,
        user_language_id="gcc-cpp23",
    )

    assert environment == {
        "PROBLEM_TIME_LIMIT": "3000",
        "PROBLEM_TIME_LIMIT_PER_RUN": "1000",
        "PROBLEM_REPETITIONS": "3",
        "PROBLEM_OUTPUT_LIMIT": "1024",
        "PROBLEM_MEMORY_LIMIT": "262144",
        "PROBLEM_PID_LIMIT": "8",
        "USER_LANGUAGE": "gcc-cpp23",
    }
