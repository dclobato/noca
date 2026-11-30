#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker staging and presentation, shared by Contest and Arena.

An output checker reuses the custom-validator row and lifecycle
(:mod:`shared.services.custom_validator`). A checker has two presentation rules:

* a replacement is staged *over* a live revision, which keeps judging until the
  candidate compiles -- so the status shows both revisions, never one hiding the
  other;
* only the **active** source is ever offered for download or viewing, labelled
  as the current active checker: no judgment records which checker judged it, so
  a candidate or a remembered older source would be presented as something it
  is not.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from shared.enumerations import CustomValidatorActiveState, CustomValidatorCandidateState
from shared.services.custom_validator import CurrentValidatorSource, ValidatorRecord

#: Download/view label; never "the checker that judged this submission".
ACTIVE_CHECKER_LABEL = "Current active checker"


@dataclass(frozen=True)
class CheckerStatusView:
    """Template-safe state of both checker revisions.

    Attributes:
        active_language_id: The active revision's language, or ``None``.
        active_state: ``VALID`` or ``RUNTIME_FAILED``, or ``None`` without one.
        candidate_language_id: The candidate's language, or ``None``.
        candidate_state: ``PENDING`` or ``INVALID``, or ``None`` without one.
        candidate_compile_log: Bounded compiler diagnostics of an ``INVALID``
            candidate.
        candidate_validated_at: When an ``INVALID`` candidate was rejected.
    """

    active_language_id: str | None = None
    active_state: CustomValidatorActiveState | None = None
    candidate_language_id: str | None = None
    candidate_state: CustomValidatorCandidateState | None = None
    candidate_compile_log: str | None = None
    candidate_validated_at: datetime | None = None

    @property
    def has_active(self) -> bool:
        """Whether an active revision exists, valid or not."""
        return self.active_state is not None

    @property
    def is_usable(self) -> bool:
        """Whether the active revision may judge submissions."""
        return self.active_state is CustomValidatorActiveState.VALID

    @property
    def polling(self) -> bool:
        """Whether a candidate is compiling, so the status should be re-polled."""
        return self.candidate_state is CustomValidatorCandidateState.PENDING

    @property
    def configured(self) -> bool:
        """Whether either revision exists."""
        return self.has_active or self.candidate_state is not None


def checker_status_view(record: ValidatorRecord | None) -> CheckerStatusView:
    """Describe both revisions of a checker problem's validator row.

    Args:
        record: The validator row, or ``None`` when no checker was ever staged.

    Returns:
        CheckerStatusView: Both revisions, independently.
    """
    if record is None:
        return CheckerStatusView()
    return CheckerStatusView(
        active_language_id=record.active_language_id,
        active_state=record.active_state,
        candidate_language_id=record.candidate_language_id,
        candidate_state=record.candidate_state,
        candidate_compile_log=record.candidate_compile_log,
        candidate_validated_at=record.candidate_validated_at,
    )


def active_checker_source(record: ValidatorRecord | None) -> CurrentValidatorSource | None:
    """Return the active checker source, never a candidate.

    Args:
        record: The validator row, if any.

    Returns:
        CurrentValidatorSource | None: The active source and language, or
        ``None`` when there is no active revision.
    """
    if record is None or record.active_source is None or record.active_language_id is None:
        return None
    return CurrentValidatorSource(source=record.active_source, language_id=record.active_language_id)
