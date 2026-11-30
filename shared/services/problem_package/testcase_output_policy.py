#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""What a problem's strategy says about each test case's ``.out`` file.

The strategy, never the presence of a file or a validator row, decides whether a
case's expected-output file is required, ignored, or optional. Every pairing,
staging, export, and download path asks this module instead of reducing the
strategy to an ``interactive`` boolean, which would silently give a ``checker``
problem standard semantics.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from shared.enumerations import ProblemValidatorType


class TestCaseOutputPolicy(StrEnum):
    """How a strategy treats the ``.out`` file of each test case."""

    __test__ = False  # A domain enum, not a pytest test class.

    REQUIRED = "required"
    """``standard``: every kept case has an expected output."""

    IGNORED = "ignored"
    """``interactive``: a ``.out`` is dropped with a warning and never stored."""

    OPTIONAL = "optional"
    """``checker``: only samples require a public output."""


def output_policy_for(validator_type: ProblemValidatorType) -> TestCaseOutputPolicy:
    """Return the ``.out`` policy of a stored strategy.

    Args:
        validator_type: The problem's stored validation strategy.

    Returns:
        TestCaseOutputPolicy: The policy every test-case path must follow.
    """
    match validator_type:
        case ProblemValidatorType.STANDARD:
            return TestCaseOutputPolicy.REQUIRED
        case ProblemValidatorType.INTERACTIVE:
            return TestCaseOutputPolicy.IGNORED
        case ProblemValidatorType.OUTPUT_CHECKER:
            return TestCaseOutputPolicy.OPTIONAL


def ships_output(policy: TestCaseOutputPolicy, *, is_sample: bool) -> bool:
    """Return whether this case is required to have a public or expected output."""
    return policy is TestCaseOutputPolicy.REQUIRED or (policy is TestCaseOutputPolicy.OPTIONAL and is_sample)


def packaged_output_path(policy: TestCaseOutputPolicy, path: Path, *, is_sample: bool) -> Path | None:
    """Return the output path for a standard case or checker sample."""
    return path if ships_output(policy, is_sample=is_sample) else None
