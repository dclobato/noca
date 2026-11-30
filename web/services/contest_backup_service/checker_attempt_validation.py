#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validate a judgment's output-checker rows in a contest backup (#381, #8).

Two things arrived with output-checker execution:

* each judgment entry may carry ``output_checker_attempts``, the checker
  attempts of its last executed case (at most two rows);
* a test-result row may carry ``internal_failure``, set when the checker failed
  internally on that case, which then has no verdict.

As in :mod:`.validator_validation`, **presence** decides in older archives.
Below :data:`~.models.OUTPUT_CHECKER_VERSION`, the key
and the column are optional -- validated and restored when present, defaulted to
``[]`` and ``false`` when absent -- and from that version on they are required.
Every rule the database's CHECK constraints enforce is checked here too, so a bad
archive is refused before anything is written.
"""

from __future__ import annotations

from typing import Any

from shared.db_schema import submission_output_checker_attempts, submission_test_results
from shared.db_schema._output_checker_attempt_table import CHECKER_VERDICTS, PROCESS_COLUMNS
from shared.enumerations import OutputCheckerFailureReason

from .models import JUDGMENT_PROVENANCE_VERSION, OUTPUT_CHECKER_VERSION, ContestBackupError
from .row_validation import row_objects, validate_child

ATTEMPTS_KEY = "output_checker_attempts"
_FAILURE_REASONS = {member.value for member in OutputCheckerFailureReason}


def optional_judgment_keys(format_version: int) -> set[str]:
    """Return the judgment-entry keys an archive of ``format_version`` may omit."""
    return {ATTEMPTS_KEY} if format_version < OUTPUT_CHECKER_VERSION else set()


def validate_test_result_row(row: dict[str, Any], judgment_id: str, format_version: int) -> dict[str, Any]:
    """Validate one test result, including the verdict/internal-failure pairing.

    Raises:
        ContestBackupError: If the row is malformed, or its verdict and
            ``internal_failure`` disagree.
    """
    optional = {"internal_failure"} if format_version < OUTPUT_CHECKER_VERSION else set()
    if format_version < JUDGMENT_PROVENANCE_VERSION:
        optional.add("test_case_ordinal")
    child = validate_child(submission_test_results, row, judgment_id, "test result", optional_columns=optional)
    if (child.get("verdict") is None) != bool(child.get("internal_failure", False)):
        raise ContestBackupError("Test result must have a verdict exactly when it is not an internal failure.")
    return child


def validate_checker_attempts(entry: dict[str, Any], judgment_id: str) -> None:
    """Validate a judgment entry's output-checker attempts, when it has any.

    Raises:
        ContestBackupError: If a row is malformed or breaks a constraint of the
            attempt table.
    """
    rows = row_objects(entry.get(ATTEMPTS_KEY, []), ATTEMPTS_KEY)
    numbers: set[int] = set()
    for row in rows:
        child = validate_child(submission_output_checker_attempts, row, judgment_id, "output checker attempt")
        number = child["attempt_number"]
        if number not in (1, 2) or number in numbers:
            raise ContestBackupError("Output checker attempt numbers must be 1 or 2, each at most once.")
        numbers.add(number)
        if child["test_case_ordinal"] < 1:
            raise ContestBackupError("Output checker attempt has an invalid test case ordinal.")
        verdict, reason = child.get("checker_verdict"), child.get("failure_reason")
        if (verdict is None) == (reason is None):
            raise ContestBackupError("Output checker attempt needs either a verdict or a failure reason.")
        if verdict is not None and verdict not in CHECKER_VERDICTS:
            raise ContestBackupError("Output checker attempt has an invalid verdict.")
        if reason is not None and reason not in _FAILURE_REASONS:
            raise ContestBackupError("Output checker attempt has an invalid failure reason.")
        if reason == OutputCheckerFailureReason.STAGING.value and any(
            child.get(column) is not None for column in PROCESS_COLUMNS
        ):
            raise ContestBackupError("A staging-failure attempt cannot carry process fields.")
        if any(
            child.get(column) is not None and child[column] < 0
            for column in ("wall_time_ms", "memory_kb", "stdout_bytes")
        ):
            raise ContestBackupError("Output checker attempt has a negative measurement.")
