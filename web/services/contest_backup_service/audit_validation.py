#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Version-aware validation of portable judgment audit metadata."""

from collections.abc import Mapping
from typing import Any

from shared.db_schema import submission_judgment_audit

from .event_validation import link_optional_columns
from .models import REJUDGE_AUDIT_VERSION, ContestBackupError
from .row_validation import validate_optional_user_reference, validate_row

REJUDGE_AUDIT_COLUMNS = {
    "actor_uberadmin_id",
    "related_judgment_id",
    "source_batch_id",
    "recovery_batch_id",
    "request_origin",
}


def validate_judgment_audit(
    row: dict[str, Any],
    judgment_id: str,
    submission_id: str,
    judgments: Mapping[str, dict[str, Any]],
    users: Mapping[str, dict[str, Any]],
    format_version: int,
) -> None:
    """Check local references while allowing external actors/batches as data only."""
    optional = REJUDGE_AUDIT_COLUMNS if format_version < REJUDGE_AUDIT_VERSION else set()
    child = validate_row(
        submission_judgment_audit,
        row,
        "judgment audit",
        optional_columns=optional | link_optional_columns(format_version),
    )
    if child.get("judgment_id") != judgment_id or child.get("submission_id") != submission_id:
        raise ContestBackupError("Judgment audit has mismatched judgment or submission id.")
    validate_optional_user_reference(child.get("actor_user_id"), users, "judgment audit actor")
    if child.get("actor_user_id") and child.get("actor_uberadmin_id"):
        raise ContestBackupError("Judgment audit cannot have both actor identities.")
    if child.get("request_origin") not in (None, "individual", "limit_change_batch", "failure_recovery_batch"):
        raise ContestBackupError("Invalid rejudge request origin.")
    related_id = child.get("related_judgment_id")
    if related_id is not None:
        related = judgments.get(related_id)
        if related is None or related.get("submission_id") != submission_id or related_id == judgment_id:
            raise ContestBackupError("Related judgment must be another judgment of the same submission.")
