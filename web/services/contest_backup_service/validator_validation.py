#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validate a backup's custom-validator row against its problem's strategy.

Restore preserves the active revision and, from version 10, a compiled
candidate awaiting authorized publication. The strategy copy must agree
with the problem. Older archives may omit the strategy copy, which restore
derives from the problem row.
"""

from __future__ import annotations

from typing import Any

from shared.db_schema import problem_custom_validators
from shared.enumerations import CustomValidatorCandidateState, ProblemValidatorType

from .models import JUDGMENT_PROVENANCE_VERSION, OUTPUT_CHECKER_VERSION, ContestBackupError
from .row_validation import as_mapping, validate_row


def validate_validator_row(
    validator: object,
    *,
    problem_id: str,
    strategy: ProblemValidatorType,
    format_version: int,
) -> dict[str, Any]:
    """Validate one problem's custom-validator row.

    Args:
        validator: The archived row.
        problem_id: The owning problem's archived id.
        strategy: The owning problem's stored strategy.
        format_version: The archive's declared version.

    Returns:
        dict[str, Any]: The validated row.

    Raises:
        ContestBackupError: If the row is malformed, names another problem or
            strategy.
    """
    optional = {"validator_type"} if format_version < OUTPUT_CHECKER_VERSION else set()
    row = validate_row(
        problem_custom_validators,
        as_mapping(validator, "custom validator"),
        "custom validator",
        optional_columns=optional,
    )
    if row.get("problem_id") != problem_id:
        raise ContestBackupError(f"Custom validator for {problem_id!r} has a mismatched problem id.")
    stated = row.get("validator_type")
    if stated is not None and stated != strategy.value:
        raise ContestBackupError(f"Custom validator for {problem_id!r} names strategy {stated!r}, not its problem's.")

    if row.get("candidate_state") == CustomValidatorCandidateState.VALIDATED.value and (
        format_version < JUDGMENT_PROVENANCE_VERSION
        or any(
            not row.get(key)
            for key in ("candidate_language_id", "candidate_source", "candidate_token", "candidate_validated_at")
        )
        or row.get("candidate_compile_log") is not None
    ):
        raise ContestBackupError("Invalid compiled candidate in contest backup.")
    return row
