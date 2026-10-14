#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-problem medians, typical size, color scale and input coherence."""

from __future__ import annotations

import math
from typing import Any

import pytest

from shared.services.similarity_reading import (
    AttemptSize,
    ComparisonState,
    PairScoreInput,
    Problem,
    ProblemReading,
    ReadingParameterError,
    ScaleState,
    index_by_pair,
    read_similarity,
    scale_intensity,
)
from tests.shared._similarity_reading_builders import people, problem_list, score

PROBLEMS = problem_list("p1", "p2")


def _first_problem(scores: list[PairScoreInput], *participants: str, sizes: Any = ()) -> ProblemReading:
    """Read the given scores and return the reading of ``p1``."""
    reading = read_similarity(participants=people(*participants), problems=PROBLEMS, scores=scores, attempt_sizes=sizes)
    return reading.problems[0]


def test_median_takes_each_compared_pair_once_including_zeros() -> None:
    """Three compared pairs out of six; the zero is one of the values."""
    scores = [score("p1", "a", "b", 0.0), score("p1", "a", "c", 0.4), score("p1", "b", "c", 1.0)]

    problem = _first_problem(scores, "a", "b", "c", "d")

    assert problem.median_score == 0.4
    assert problem.scale_state is ScaleState.CONTRAST
    assert sum(cell.state is ComparisonState.COMPARED for cell in problem.cells) == 3


def test_median_of_an_even_count_is_the_mean_of_the_middle_values() -> None:
    """Two compared pairs give the value halfway between them."""
    problem = _first_problem([score("p1", "a", "b", 0.2), score("p1", "a", "c", 0.6)], "a", "b", "c")

    assert problem.median_score == pytest.approx(0.4)


def test_median_is_absent_without_compared_pairs() -> None:
    """No comparison gives no median, not a median of zero."""
    problem = _first_problem([], "a", "b")

    assert problem.median_score is None
    assert problem.scale_state is ScaleState.NO_DATA
    assert problem.typical_size_bytes is None
    assert [cell.intensity for cell in problem.cells] == [0.0]


def test_median_follows_the_universe() -> None:
    """Dropping a participant drops its pairs from the median; reinstating restores it."""
    scores = [score("p1", "a", "b", 0.2), score("p1", "a", "c", 0.9), score("p1", "b", "c", 1.0)]

    assert _first_problem(scores, "a", "b", "c").median_score == 0.9
    assert _first_problem(scores, "a", "b").median_score == 0.2
    assert _first_problem(scores, "a").median_score is None
    assert _first_problem(scores, "c", "b", "a").median_score == 0.9


def test_cells_keep_the_raw_score_next_to_the_intensity() -> None:
    """Up to the median is neutral; above it the scale runs to 1.0 at a score of 1.0."""
    scores = [
        score("p1", "a", "b", 0.2),
        score("p1", "a", "c", 0.6),
        score("p1", "a", "d", 0.8),
        score("p1", "b", "c", 0.6),
        score("p1", "b", "d", 1.0),
    ]

    problem = _first_problem(scores, "a", "b", "c", "d")

    assert problem.median_score == 0.6
    cells = index_by_pair(problem.cells)
    assert (cells["a", "b"].score, cells["a", "b"].intensity) == (0.2, 0.0)
    assert (cells["a", "c"].score, cells["a", "c"].intensity) == (0.6, 0.0)
    assert cells["a", "d"].score == 0.8
    assert cells["a", "d"].intensity == pytest.approx(0.5)
    assert cells["b", "d"].intensity == 1.0
    assert cells["c", "d"].score is None
    assert cells["c", "d"].intensity == 0.0


@pytest.mark.parametrize(
    ("value", "median", "expected"),
    [(0.5, None, 0.0), (0.3, 0.5, 0.0), (0.5, 0.5, 0.0), (0.75, 0.5, 0.5), (1.0, 0.5, 1.0), (1.0, 0.0, 1.0)],
)
def test_scale_intensity(value: float, median: float | None, expected: float) -> None:
    """The transform is zero up to the median and linear above it."""
    assert scale_intensity(value, median) == pytest.approx(expected)


def test_median_of_one_gives_no_contrast_and_neutral_cells() -> None:
    """When most pairs are identical the scale has no range and says so."""
    scores = [score("p1", "a", "b", 1.0), score("p1", "a", "c", 1.0), score("p1", "b", "c", 0.3)]

    problem = _first_problem(scores, "a", "b", "c")

    assert problem.median_score == 1.0
    assert problem.scale_state is ScaleState.NO_CONTRAST
    assert [cell.intensity for cell in problem.cells] == [0.0, 0.0, 0.0]
    assert sorted(cell.score for cell in problem.cells if cell.score is not None) == [0.3, 1.0, 1.0]
    assert scale_intensity(1.0, 1.0) == 0.0


def test_typical_size_uses_every_eligible_attempt_of_the_universe() -> None:
    """The median covers all attempts supplied, not the two witnesses, and only the universe."""
    sizes = [
        AttemptSize("p1", "a", 100),
        AttemptSize("p1", "a", 120),
        AttemptSize("p1", "a", 2000),
        AttemptSize("p1", "b", 140),
        AttemptSize("p1", "gone", 9000),
        AttemptSize("p2", "b", 7),
    ]
    scores = [score("p1", "a", "b", 1.0)]

    reading = read_similarity(participants=people("a", "b"), problems=PROBLEMS, scores=scores, attempt_sizes=sizes)

    assert reading.problems[0].typical_size_bytes == 130.0
    assert reading.problems[1].typical_size_bytes == 7.0
    assert _first_problem(scores, "a", "b", "gone", sizes=sizes).typical_size_bytes == 140.0


def test_purged_problem_is_listed_without_scores_or_statistics() -> None:
    """A purged problem keeps its retained key and gets nothing fabricated."""
    # Arena keeps ``snapshot_problem_key`` after a purge while the live
    # ``problem_id`` becomes NULL; that key is what identifies the problem here.
    problems = [*PROBLEMS, Problem("snapshot-key-of-purged", sort_key="p1b", available=False)]

    reading = read_similarity(
        participants=people("a", "b"),
        problems=problems,
        scores=[score("p1", "a", "b", 1.0), score("p2", "a", "b", 1.0)],
    )

    assert [problem.problem_id for problem in reading.problems] == ["p1", "snapshot-key-of-purged", "p2"]
    purged = reading.problems[1]
    assert (purged.available, purged.selected, purged.cells) == (False, False, ())
    assert (purged.median_score, purged.typical_size_bytes, purged.scale_state) == (None, None, ScaleState.NO_DATA)
    assert reading.parameters.selected_problems == ("p1", "p2")
    assert len(reading.groups) == 1


@pytest.mark.parametrize(
    "bad_score",
    [
        score("other", "a", "b", 0.5),
        score("purged", "a", "b", 0.5),
        score("p1", "a", "a", 0.5),
        score("p1", "a", "b", 1.01),
        score("p1", "a", "b", -0.1),
        score("p1", "a", "b", math.nan),
        score("p1", "a", "b", math.inf),
        score("p1", "x", "y", 1.5),
    ],
)
def test_incoherent_scores_raise(bad_score: PairScoreInput) -> None:
    """A score that cannot be true is refused, even between outsiders."""
    problems = [*PROBLEMS, Problem("purged", available=False)]

    with pytest.raises(ValueError) as raised:
        read_similarity(participants=people("a", "b"), problems=problems, scores=[bad_score])

    assert not isinstance(raised.value, ReadingParameterError)


def test_repeated_pair_raises_in_either_order() -> None:
    """The same problem and pair twice is refused, reversed or not."""
    scores = [score("p1", "a", "b", 0.5), score("p1", "b", "a", 0.6)]

    with pytest.raises(ValueError, match="more than once"):
        read_similarity(participants=people("a", "b"), problems=PROBLEMS, scores=scores)


def test_repeated_participant_raises() -> None:
    """The same participant twice in the universe is refused."""
    with pytest.raises(ValueError, match="more than once"):
        read_similarity(participants=people("a", "a"), problems=PROBLEMS, scores=[])


@pytest.mark.parametrize(
    "size", [AttemptSize("other", "a", 1), AttemptSize("p1", "a", -1), AttemptSize("p1", "a", True)]
)
def test_incoherent_sizes_raise(size: AttemptSize) -> None:
    """A size for an unknown problem or that is not a non-negative integer is refused."""
    with pytest.raises(ValueError):
        read_similarity(participants=people("a", "b"), problems=PROBLEMS, scores=[], attempt_sizes=[size])
