#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Normalization of the selection, the threshold and N."""

from __future__ import annotations

import math
from typing import Any

import pytest

from shared.services.similarity_reading import (
    DEFAULT_THRESHOLD,
    INVALID_MINIMUM_PROBLEMS,
    INVALID_THRESHOLD,
    UNKNOWN_PROBLEM,
    MinimumProblemsMode,
    Problem,
    ReadingParameterError,
    RequestedParameters,
    automatic_minimum_problems,
    normalize_parameters,
)
from tests.shared._similarity_reading_builders import problem_list

EIGHT = problem_list("p1", "p2", "p3", "p4", "p5", "p6", "p7", "p8")


def test_defaults_select_every_problem_with_threshold_and_automatic_minimum() -> None:
    """Nothing requested gives all problems, 0.9 and half of them rounded up."""
    effective = normalize_parameters(EIGHT)

    assert effective.selected_problems == ("p1", "p2", "p3", "p4", "p5", "p6", "p7", "p8")
    assert effective.threshold == DEFAULT_THRESHOLD == 0.9
    assert effective.minimum_problems_mode is MinimumProblemsMode.AUTO
    assert effective.minimum_problems_requested is None
    assert effective.minimum_problems == 4
    assert effective.groups_applicable is True


@pytest.mark.parametrize(
    ("selected_count", "expected"),
    [(0, None), (1, None), (2, 2), (3, 2), (4, 2), (5, 3), (6, 3), (7, 4), (8, 4), (9, 5)],
)
def test_automatic_minimum_is_half_rounded_up_with_a_floor_of_two(selected_count: int, expected: int | None) -> None:
    """Automatic N is max(2, ceil(m / 2)) and does not exist below two problems."""
    assert automatic_minimum_problems(selected_count) == expected


def test_omitted_selection_differs_from_an_empty_one() -> None:
    """None means all problems; an empty sequence means none, without error."""
    omitted = normalize_parameters(EIGHT, RequestedParameters(problems=None))
    empty = normalize_parameters(EIGHT, RequestedParameters(problems=()))

    assert len(omitted.selected_problems) == 8
    assert empty.selected_problems == ()
    assert empty.minimum_problems is None
    assert empty.groups_applicable is False


def test_a_single_problem_is_a_valid_selection_without_minimum() -> None:
    """One selected problem is accepted; N does not apply and is never 0 or 1."""
    effective = normalize_parameters(EIGHT, RequestedParameters(problems=["p3"]))

    assert effective.selected_problems == ("p3",)
    assert effective.minimum_problems is None
    assert effective.minimum_problems_mode is MinimumProblemsMode.AUTO
    assert effective.groups_applicable is False


def test_selection_is_returned_in_problem_order_without_duplicates() -> None:
    """The requested order and repetitions do not survive normalization."""
    effective = normalize_parameters(EIGHT, RequestedParameters(problems=["p7", "p2", "p7", "p5"]))

    assert effective.selected_problems == ("p2", "p5", "p7")
    assert effective.minimum_problems == 2


def test_problem_order_follows_the_sort_key_then_the_identifier() -> None:
    """Problems sort by key, with the identifier deciding equal keys."""
    problems = [Problem("b", "2"), Problem("z", "1"), Problem("a", "2")]

    assert normalize_parameters(problems).selected_problems == ("z", "a", "b")
    assert normalize_parameters(reversed(problems)).selected_problems == ("z", "a", "b")


def test_manual_minimum_is_kept_and_stays_manual() -> None:
    """A manual N within range is used as given."""
    effective = normalize_parameters(EIGHT, RequestedParameters(minimum_problems=6))

    assert effective.minimum_problems_mode is MinimumProblemsMode.MANUAL
    assert effective.minimum_problems_requested == 6
    assert effective.minimum_problems == 6


def test_manual_minimum_is_capped_at_the_selection_and_stays_manual() -> None:
    """A manual N above m becomes m, and the request is still reported."""
    effective = normalize_parameters(EIGHT, RequestedParameters(problems=["p1", "p2", "p3"], minimum_problems=7))

    assert effective.minimum_problems_mode is MinimumProblemsMode.MANUAL
    assert effective.minimum_problems_requested == 7
    assert effective.minimum_problems == 3


@pytest.mark.parametrize("selection", [(), ("p1",)])
def test_manual_minimum_with_fewer_than_two_problems_is_valid_but_not_applied(selection: tuple[str, ...]) -> None:
    """Manual mode survives a selection too small for N to apply."""
    effective = normalize_parameters(EIGHT, RequestedParameters(problems=selection, minimum_problems=4))

    assert effective.minimum_problems_mode is MinimumProblemsMode.MANUAL
    assert effective.minimum_problems_requested == 4
    assert effective.minimum_problems is None
    assert effective.groups_applicable is False


@pytest.mark.parametrize("minimum", [1, 0, -3, 2.0, 2.5, True, "3", math.nan])
def test_invalid_manual_minimum_is_rejected(minimum: Any) -> None:
    """N below 2 or not an integer is rejected, whatever the selection."""
    for selection in (None, ()):
        with pytest.raises(ReadingParameterError) as raised:
            normalize_parameters(EIGHT, RequestedParameters(problems=selection, minimum_problems=minimum))
        assert raised.value.code == INVALID_MINIMUM_PROBLEMS


@pytest.mark.parametrize("threshold", [0, 0.0, 1, 1.0, 0.5, 0.9])
def test_thresholds_within_bounds_are_accepted_as_floats(threshold: float) -> None:
    """Both bounds are valid and the effective threshold is a float."""
    effective = normalize_parameters(EIGHT, RequestedParameters(threshold=threshold))

    assert effective.threshold == threshold
    assert isinstance(effective.threshold, float)


@pytest.mark.parametrize("threshold", [-0.01, 1.01, math.nan, math.inf, -math.inf, True, "0.9", None])
def test_invalid_threshold_is_rejected(threshold: Any) -> None:
    """A threshold outside [0, 1], not finite or not a number is rejected."""
    with pytest.raises(ReadingParameterError) as raised:
        normalize_parameters(EIGHT, RequestedParameters(threshold=threshold))

    assert raised.value.code == INVALID_THRESHOLD


def test_unknown_problem_is_rejected() -> None:
    """A selected identifier that is not a problem of the grouper is rejected."""
    with pytest.raises(ReadingParameterError) as raised:
        normalize_parameters(EIGHT, RequestedParameters(problems=["p1", "other"]))

    assert raised.value.code == UNKNOWN_PROBLEM
    assert isinstance(raised.value, ValueError)


def test_unavailable_problem_is_left_out_of_all_and_rejected_when_selected() -> None:
    """A purged problem is never selected, by default or explicitly."""
    problems = [*problem_list("p1", "p2", "p3"), Problem("purged-key", sort_key="p2b", available=False)]

    assert normalize_parameters(problems).selected_problems == ("p1", "p2", "p3")
    assert normalize_parameters(problems).minimum_problems == 2
    with pytest.raises(ReadingParameterError) as raised:
        normalize_parameters(problems, RequestedParameters(problems=["p1", "purged-key"]))
    assert raised.value.code == UNKNOWN_PROBLEM


def test_a_bare_string_is_not_a_selection() -> None:
    """A string would be read as its characters, so it is refused outright."""
    with pytest.raises(TypeError):
        normalize_parameters(EIGHT, RequestedParameters(problems="p1"))


def test_duplicated_problem_is_an_incoherent_input() -> None:
    """The same problem twice is a caller error, not a user one."""
    with pytest.raises(ValueError, match="more than once") as raised:
        normalize_parameters(problem_list("p1", "p1"))

    assert not isinstance(raised.value, ReadingParameterError)
