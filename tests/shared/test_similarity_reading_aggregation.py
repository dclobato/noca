#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Recurrence counts and their projection onto the universe."""

from __future__ import annotations

from itertools import combinations

from shared.services.similarity_reading import (
    AggregatePair,
    ComparisonState,
    RequestedParameters,
    SimilarityReading,
    canonical_pair,
    index_by_pair,
    read_similarity,
)
from tests.shared._similarity_reading_builders import people, problem_list, score

PROBLEMS = problem_list("p1", "p2", "p3")


def _pair(reading: SimilarityReading, first: str, second: str) -> AggregatePair:
    """Return the aggregate entry of two participants, in either order."""
    return index_by_pair(reading.aggregate)[canonical_pair(first, second)]


def test_threshold_is_inclusive_and_compares_the_raw_score() -> None:
    """A score equal to the threshold counts; one just below it does not."""
    scores = [score("p1", "a", "b", 0.9), score("p2", "a", "b", 0.8999999), score("p3", "a", "b", 0.90000001)]

    reading = read_similarity(participants=people("a", "b"), problems=PROBLEMS, scores=scores)

    pair = _pair(reading, "a", "b")
    assert pair.count == 2
    assert pair.matched_problems == ("p1", "p3")
    assert pair.compared_problems == 3


def test_each_problem_counts_at_most_once() -> None:
    """The count never exceeds the number of selected problems."""
    scores = [score(problem, "a", "b", 1.0) for problem in ("p1", "p2", "p3")]

    reading = read_similarity(participants=people("a", "b"), problems=PROBLEMS, scores=scores)

    assert _pair(reading, "a", "b").count == 3


def test_zero_count_differs_from_no_comparison() -> None:
    """A compared pair below the threshold has count 0; an uncompared one has none."""
    scores = [score("p1", "a", "b", 0.0), score("p2", "a", "b", 0.5)]

    reading = read_similarity(participants=people("a", "b", "c"), problems=PROBLEMS, scores=scores)

    compared = _pair(reading, "a", "b")
    assert (compared.state, compared.count, compared.compared_problems) == (ComparisonState.COMPARED, 0, 2)
    missing = _pair(reading, "a", "c")
    assert (missing.state, missing.count, missing.compared_problems) == (ComparisonState.NO_COMPARISON, None, 0)
    assert missing.matched_problems == ()


def test_unselected_problems_do_not_count_and_can_remove_every_comparison() -> None:
    """Selection changes the count, and a pair compared only elsewhere has none."""
    scores = [score("p1", "a", "b", 1.0), score("p2", "a", "b", 1.0), score("p3", "a", "c", 1.0)]
    participants = people("a", "b", "c")

    reading = read_similarity(
        participants=participants,
        problems=PROBLEMS,
        scores=scores,
        requested=RequestedParameters(problems=["p1", "p2"]),
    )

    assert _pair(reading, "a", "b").count == 2
    assert _pair(reading, "a", "c").state is ComparisonState.NO_COMPARISON
    by_problem = {problem.problem_id: problem for problem in reading.problems}
    assert by_problem["p3"].selected is False
    assert index_by_pair(by_problem["p3"].cells)[("a", "c")].score == 1.0


def test_threshold_changes_the_count_without_new_scores() -> None:
    """The same scores read with another threshold give another count."""
    scores = [score("p1", "a", "b", 0.7), score("p2", "a", "b", 0.95)]
    participants = people("a", "b")

    strict = read_similarity(participants=participants, problems=PROBLEMS, scores=scores)
    loose = read_similarity(
        participants=participants, problems=PROBLEMS, scores=scores, requested=RequestedParameters(threshold=0.7)
    )
    everything = read_similarity(
        participants=participants, problems=PROBLEMS, scores=scores, requested=RequestedParameters(threshold=0)
    )

    assert (_pair(strict, "a", "b").count, _pair(loose, "a", "b").count) == (1, 2)
    assert _pair(everything, "a", "b").count == 2


def test_scores_of_participants_outside_the_universe_are_dropped() -> None:
    """Removing a participant removes its pairs; reinstating brings them back."""
    scores = [score(problem, "a", "b", 1.0) for problem in ("p1", "p2")] + [score("p1", "b", "c", 1.0)]

    full = read_similarity(participants=people("a", "b", "c"), problems=PROBLEMS, scores=scores)
    without_b = read_similarity(participants=people("a", "c"), problems=PROBLEMS, scores=scores)
    again = read_similarity(participants=people("a", "b", "c"), problems=PROBLEMS, scores=scores)

    assert without_b.participants == ("a", "c")
    assert [pair.state for pair in without_b.aggregate] == [ComparisonState.NO_COMPARISON]
    assert without_b.groups == ()
    assert all(not cell.score for problem in without_b.problems for cell in problem.cells)
    assert _pair(full, "a", "b").count == 2
    assert again == full


def test_participant_without_submissions_is_part_of_every_matrix() -> None:
    """Someone with no score still gets a row, made of uncompared cells."""
    reading = read_similarity(
        participants=people("a", "b", "idle"), problems=PROBLEMS, scores=[score("p1", "a", "b", 1.0)]
    )

    assert "idle" in reading.participants
    assert _pair(reading, "idle", "a").state is ComparisonState.NO_COMPARISON
    for problem in reading.problems:
        assert index_by_pair(problem.cells)[canonical_pair("idle", "b")].state is ComparisonState.NO_COMPARISON


def test_every_matrix_lists_each_unordered_pair_once_in_the_same_order() -> None:
    """Matrices are symmetric, complete and share one row and column order."""
    participants = people("d", "b", "a", "c")
    scores = [score("p1", "c", "a", 0.95), score("p2", "a", "c", 0.95), score("p1", "d", "b", 0.2)]

    reading = read_similarity(participants=participants, problems=PROBLEMS, scores=scores)

    expected = [canonical_pair(first, second) for first, second in combinations(reading.participants, 2)]
    assert len(expected) == 6
    assert [(pair.participant_low, pair.participant_high) for pair in reading.aggregate] == expected
    for problem in reading.problems:
        assert [(cell.participant_low, cell.participant_high) for cell in problem.cells] == expected
    assert _pair(reading, "a", "c") is _pair(reading, "c", "a")
    assert all(pair.participant_low < pair.participant_high for pair in reading.aggregate)


def test_reversed_pair_order_is_canonicalized_with_its_witnesses() -> None:
    """A score given high-first keeps each witness with its participant."""
    reading = read_similarity(participants=people("a", "b"), problems=PROBLEMS, scores=[score("p1", "b", "a", 0.4)])

    cell = index_by_pair(reading.problems[0].cells)[("a", "b")]
    assert (cell.participant_low, cell.submission_low) == ("a", "p1:a")
    assert (cell.participant_high, cell.submission_high) == ("b", "p1:b")
