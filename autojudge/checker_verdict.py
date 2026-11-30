#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Pure classification of one output-checker attempt (#381).

The checker's exit code is the verdict: ``0`` AC, ``1`` WA, ``2`` PE. Exit code
``3`` (the checker's own contract abort) and any other clean exit carry no
verdict and are never retried, because running the same checker on the same
files again cannot change them.

Everything else is a failure to obtain a clean exit, owned either by the
checker or by the worker -- the split #368 drew for interactive validators:

* the checker's own crashes (retried once, and contained after two): a signal
  other than ``SIGKILL``, the watchdog, or a process that ended with no status;
* the worker's faults (retried once, never contained): a broken output stream or
  missing/unusable isolate metadata (``COMMUNICATION``), an exception around the
  attempt, or a ``SIGKILL``. The checker runs without an isolate memory limit, so
  that signal comes from outside it: the container cgroup, the host OOM killer
  or Docker. A checker that exhausts its container's memory is therefore treated
  as operational, the same known limitation as an interactive validator.
* staging failures, before the checker started (retried once, never contained).
"""

from __future__ import annotations

import signal
from dataclasses import dataclass
from enum import StrEnum

from autojudge.types import IsolateMeta
from shared.enumerations import OutputCheckerFailureReason, Verdict

CHECKER_EXIT_VERDICTS: dict[int, Verdict] = {0: Verdict.AC, 1: Verdict.WA, 2: Verdict.PE}
CHECKER_CONTRACT_EXIT_CODE = 3


class CheckerOutcomeKind(StrEnum):
    """What a checker attempt's outcome means for the rest of the case."""

    VERDICT = "verdict"  # a clean 0/1/2 exit
    CONTRACT = "contract"  # a clean exit without a verdict; never retried
    CRASH = "crash"  # the checker's own failure; retried, contained after two
    LOCAL = "local"  # the worker's fault; retried, never contained
    STAGING = "staging"  # the inputs could not be staged; retried, never contained


@dataclass(frozen=True)
class CheckerClassification:
    """One attempt's outcome: a verdict or a typed failure, never both."""

    kind: CheckerOutcomeKind
    verdict: Verdict | None = None
    failure_reason: OutputCheckerFailureReason | None = None

    @property
    def retryable(self) -> bool:
        """Whether a second attempt could produce a different outcome."""
        return self.kind in (CheckerOutcomeKind.CRASH, CheckerOutcomeKind.LOCAL, CheckerOutcomeKind.STAGING)


STAGING_FAILURE = CheckerClassification(CheckerOutcomeKind.STAGING, failure_reason=OutputCheckerFailureReason.STAGING)
OPERATIONAL_FAILURE = CheckerClassification(
    CheckerOutcomeKind.LOCAL, failure_reason=OutputCheckerFailureReason.OPERATIONAL
)
COMMUNICATION_FAILURE = CheckerClassification(
    CheckerOutcomeKind.LOCAL, failure_reason=OutputCheckerFailureReason.COMMUNICATION
)
WATCHDOG_FAILURE = CheckerClassification(CheckerOutcomeKind.CRASH, failure_reason=OutputCheckerFailureReason.WATCHDOG)


def classify_checker_exit(meta: IsolateMeta | None, *, stream_failed: bool) -> CheckerClassification:
    """Classify a checker process that ran to completion (the watchdog did not fire).

    Args:
        meta: The checker's freshly written isolate metadata, or ``None`` when it
            is missing or unusable.
        stream_failed: Whether the attached output stream ended with an error.

    Returns:
        CheckerClassification: The attempt's outcome.
    """
    if stream_failed or meta is None:
        return COMMUNICATION_FAILURE
    if meta.exit_signal is not None:
        if meta.exit_signal == signal.SIGKILL:
            return OPERATIONAL_FAILURE
        return CheckerClassification(CheckerOutcomeKind.CRASH, failure_reason=OutputCheckerFailureReason.SIGNAL)
    if meta.exit_code is None:
        return CheckerClassification(CheckerOutcomeKind.CRASH, failure_reason=OutputCheckerFailureReason.STARTUP)
    verdict = CHECKER_EXIT_VERDICTS.get(meta.exit_code)
    if verdict is not None:
        return CheckerClassification(CheckerOutcomeKind.VERDICT, verdict=verdict)
    if meta.exit_code == CHECKER_CONTRACT_EXIT_CODE:
        return CheckerClassification(
            CheckerOutcomeKind.CONTRACT, failure_reason=OutputCheckerFailureReason.CONTRACT_EXIT
        )
    return CheckerClassification(
        CheckerOutcomeKind.CONTRACT, failure_reason=OutputCheckerFailureReason.UNDOCUMENTED_EXIT
    )
