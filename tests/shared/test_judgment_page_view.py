#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Judgeability summaries for the shared judgment-data editor."""

from dataclasses import replace

from shared.enumerations import CustomValidatorCandidateState, ProblemValidatorType
from shared.services.custom_validator import status_view
from shared.services.judgment_page_view import build_judgment_nav, build_judgment_readiness
from shared.services.problem_judgeability import ProblemJudgeabilityFacts
from tests.shared.test_custom_validator_service import Record


def _facts(
    strategy: ProblemValidatorType,
    *,
    total: int,
    secret: int = 0,
    missing_output: int = 0,
    active_validator: bool = False,
) -> ProblemJudgeabilityFacts:
    """Return canonical facts for one readiness scenario."""
    return ProblemJudgeabilityFacts(
        strategy=strategy,
        total_case_count=total,
        secret_case_count=secret,
        cases_missing_expected_output=missing_output,
        has_active_valid_validator=active_validator,
    )


def test_a_standard_problem_without_cases_is_incomplete() -> None:
    """A validator-free strategy still needs at least one test case."""
    readiness = build_judgment_readiness(
        facts=_facts(ProblemValidatorType.STANDARD, total=0),
        validator_status=status_view(None),
    )

    assert readiness.state == "incomplete"
    assert readiness.label == "Judgment data incomplete"
    assert readiness.detail == "Add at least one test case."


def test_a_standard_problem_with_cases_is_ready() -> None:
    """The summary carries the module-owned rejudge handoff unchanged."""
    readiness = build_judgment_readiness(
        facts=_facts(ProblemValidatorType.STANDARD, total=2),
        validator_status=status_view(None),
        has_submissions=True,
        rejudge_url="/rejudge",
        rejudge_return_path="/judgment/test-cases",
    )

    assert readiness.state == "ready"
    assert readiness.detail == "2 test cases are configured."
    assert readiness.has_submissions is True
    assert readiness.rejudge_url == "/rejudge"
    assert readiness.rejudge_return_path == "/judgment/test-cases"


def test_an_interactive_problem_waiting_for_its_first_validator_is_pending() -> None:
    """Compilation is distinct from a missing or failed validator."""
    pending = replace(status_view(None), configured=True, usable=False, polling=True)

    readiness = build_judgment_readiness(
        facts=_facts(ProblemValidatorType.INTERACTIVE, total=1, secret=1),
        validator_status=pending,
    )

    assert readiness.state == "pending"
    assert readiness.label == "Validator compiling"


def test_an_active_interactive_problem_stays_ready_during_replacement() -> None:
    """A compiling candidate does not hide a still-valid active revision."""
    active_with_candidate = replace(status_view(None), configured=True, usable=True, polling=True)

    readiness = build_judgment_readiness(
        facts=_facts(
            ProblemValidatorType.INTERACTIVE,
            total=3,
            secret=3,
            active_validator=True,
        ),
        validator_status=active_with_candidate,
    )

    assert readiness.state == "ready"
    assert readiness.detail == "The active validator is ready while a replacement compiles."


def test_an_unusable_interactive_validator_has_a_recovery_step() -> None:
    """A failed or runtime-disabled validator is not presented as ready."""
    unavailable = replace(status_view(None), configured=True, usable=False)

    readiness = build_judgment_readiness(
        facts=_facts(ProblemValidatorType.INTERACTIVE, total=1, secret=1),
        validator_status=unavailable,
    )

    assert readiness.state == "incomplete"
    assert readiness.detail == "Upload and validate an interactive validator."


def test_missing_standard_outputs_never_read_as_ready() -> None:
    """The header follows the same storage contract as execution gates."""
    readiness = build_judgment_readiness(
        facts=_facts(ProblemValidatorType.STANDARD, total=2, missing_output=1),
        validator_status=status_view(None),
    )

    assert readiness.state == "incomplete"
    assert readiness.detail == "Replace every test case that has no expected output."


def test_an_output_checker_problem_has_a_checker_page_and_no_interactions() -> None:
    urls = {"test-cases": "/cases", "validator": "/checker", "interactions": "/interactions"}
    nav = build_judgment_nav(validator_type=ProblemValidatorType.OUTPUT_CHECKER, urls=urls)

    assert [(item.key, item.label) for item in nav] == [("test-cases", "Test cases"), ("validator", "Output checker")]


def test_an_output_checker_problem_without_a_checker_names_both_steps() -> None:
    readiness = build_judgment_readiness(
        facts=_facts(ProblemValidatorType.OUTPUT_CHECKER, total=0),
        validator_status=status_view(None),
    )

    assert readiness.state == "incomplete"
    assert readiness.detail == "Upload and validate an output checker. Add at least one test case."


def test_an_output_checker_waiting_for_its_first_checker_is_pending() -> None:
    record = Record(candidate_language_id="python3", candidate_source="src", candidate_token="t")
    record.candidate_state = CustomValidatorCandidateState.PENDING
    readiness = build_judgment_readiness(
        facts=_facts(ProblemValidatorType.OUTPUT_CHECKER, total=1),
        validator_status=status_view(record),
    )

    assert readiness.state == "pending"
    assert readiness.detail == "Checker compilation is still in progress."


def test_an_output_checker_with_a_case_and_a_valid_checker_is_ready() -> None:
    readiness = build_judgment_readiness(
        facts=_facts(ProblemValidatorType.OUTPUT_CHECKER, total=1, missing_output=1, active_validator=True),
        validator_status=status_view(None),
    )

    assert readiness.state == "ready"
    assert "active checker" in readiness.detail
