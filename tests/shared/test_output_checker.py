#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker staging, promotion, and status on the shared validator row (#382)."""

from __future__ import annotations

from datetime import UTC, datetime

from shared.enumerations import CustomValidatorActiveState, CustomValidatorCandidateState
from shared.services.custom_validator import promote_candidate, reject_candidate, remove_validator, stage_candidate
from shared.services.output_checker import (
    active_checker_source,
    checker_status_view,
)
from tests.shared.test_custom_validator_service import Record


def _active_record() -> Record:
    """A record whose active checker uses ``_OLD``."""
    return Record(
        active_language_id="python3",
        active_source="old",
        active_state=CustomValidatorActiveState.VALID,
        active_validated_at=datetime(2026, 11, 1, tzinfo=UTC),
    )


def test_staging_writes_the_candidate_and_leaves_the_active_checker() -> None:
    record = _active_record()

    token = stage_candidate(record, language_id="cpp", source="new")

    assert record.candidate_token == token
    assert record.candidate_state is CustomValidatorCandidateState.PENDING


def test_promotion_moves_language_source__together() -> None:
    record = _active_record()
    token = stage_candidate(record, language_id="cpp", source="new")

    assert promote_candidate(record, token=token) is True

    assert (record.active_language_id, record.active_source) == ("cpp", "new")
    assert record.candidate_source is None


def test_a_rejected_candidate_keeps_its_source_and_the_previous_active_revision() -> None:
    record = _active_record()
    token = stage_candidate(record, language_id="cpp", source="new")

    assert reject_candidate(record, token=token, compile_log="error: nope") is True

    assert record.candidate_state is CustomValidatorCandidateState.INVALID
    assert (record.active_language_id, record.active_source) == ("python3", "old")


def test_a_stale_token_promotes_nothing() -> None:
    record = _active_record()
    stage_candidate(record, language_id="cpp", source="new")

    assert promote_candidate(record, token="stale") is False


def test_removal_clears_both_revisions_() -> None:
    record = _active_record()
    stage_candidate(record, language_id="cpp", source="new")

    remove_validator(record)


def test_the_status_shows_the_active_checker_while_a_replacement_compiles() -> None:
    record = _active_record()
    stage_candidate(record, language_id="cpp", source="new")

    status = checker_status_view(record)

    assert status.is_usable is True
    assert status.polling is True
    assert status.active_language_id == "python3"
    assert status.candidate_language_id == "cpp"


def test_the_status_of_a_problem_that_never_had_a_checker() -> None:
    status = checker_status_view(None)

    assert status.configured is False
    assert status.is_usable is False
    assert status.active_language_id is None
    assert status.candidate_language_id is None


def test_only_the_active_source_is_ever_offered() -> None:
    record = Record()
    stage_candidate(record, language_id="cpp", source="candidate")

    assert active_checker_source(record) is None
    promote_candidate(record, token=record.candidate_token or "")
    source = active_checker_source(record)
    assert source is not None
    assert (source.language_id, source.source) == ("cpp", "candidate")
