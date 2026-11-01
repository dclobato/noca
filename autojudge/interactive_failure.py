#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Separate judge-infrastructure failures from validator failures in interactive judging.

An interactive case that ends with no verdict is either the validator's fault or
the worker's. Only the first is evidence about the problem: blaming the
validator for a local failure would let one broken worker disable a healthy
problem everywhere. This module names the local causes so the caller can raise a
typed :class:`~autojudge.operational.JudgeOperationalError` instead.

Local causes:

* any exception while acquiring, seeding, or running the container pair -- the
  bridge never produced an outcome to judge the validator by;
* ``COMMUNICATION`` -- the attached streams failed or the validator's isolate
  metadata is missing, both of which are Docker/isolate faults;
* a validator killed by ``SIGKILL`` outside the watchdog. The validator runs in
  isolate without a memory limit of its own, so that signal comes from outside
  it: the container cgroup, the host OOM killer, or Docker.

A validator-side watchdog stall, any other signal, and an exit with no status
remain validator failures.
"""

from __future__ import annotations

import signal

import docker.errors

from autojudge.interactive_runner import InteractiveAttemptResult
from autojudge.operational import JudgeConfigurationError, JudgeOperationalError, OperationalFailureReason
from autojudge.pool import PoolExhaustedError, PoolShutdownError
from shared.enumerations import CustomValidatorCrashReason


def operational_reason_for_exception(exc: BaseException) -> OperationalFailureReason:
    """Map an exception raised around an interactive attempt to a stable reason.

    Args:
        exc: The exception that prevented the attempt from producing an outcome.

    Returns:
        OperationalFailureReason: The low-cardinality reason to persist.
    """
    if isinstance(exc, JudgeOperationalError):
        return exc.reason
    if isinstance(exc, PoolExhaustedError):
        return OperationalFailureReason.POOL_EXHAUSTED
    if isinstance(exc, PoolShutdownError):
        return OperationalFailureReason.POOL_SHUTDOWN
    if isinstance(exc, docker.errors.ImageNotFound):
        return OperationalFailureReason.MISSING_IMAGE
    return OperationalFailureReason.INTERACTION


def interactive_operational_failure(
    result: InteractiveAttemptResult,
    infrastructure_error: BaseException | None,
) -> JudgeOperationalError | None:
    """Return the operational failure behind a verdictless attempt, if it was local.

    Args:
        result: One attempt's result.
        infrastructure_error: The exception that replaced that attempt's
            outcome, or ``None`` when the bridge ran to completion.

    Returns:
        JudgeOperationalError | None: The failure to raise, or ``None`` when the
        attempt has a verdict or its failure is attributable to the validator.
    """
    if result.classification.verdict is not None:
        return None
    if infrastructure_error is not None:
        reason = operational_reason_for_exception(infrastructure_error)
        message = f"Interactive judging infrastructure failed: {infrastructure_error}"
        if reason in (OperationalFailureReason.MISSING_IMAGE, OperationalFailureReason.MISSING_LANGUAGE):
            return JudgeConfigurationError(reason, message)
        return JudgeOperationalError(reason, message)
    if result.crash_reason is CustomValidatorCrashReason.COMMUNICATION:
        return JudgeOperationalError(
            OperationalFailureReason.INTERACTION,
            "Interactive bridge or validator metadata failed on this worker",
        )
    if result.crash_reason is CustomValidatorCrashReason.SIGNAL and result.validator_signal == signal.SIGKILL:
        return JudgeOperationalError(
            OperationalFailureReason.VALIDATOR_KILLED,
            "The validator was killed by SIGKILL from outside isolate",
        )
    return None
