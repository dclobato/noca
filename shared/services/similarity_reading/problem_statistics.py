#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-problem context: median score, typical size and the color scale.

The median score takes each compared unordered pair of the universe once,
zeros included. Pairs without a comparison, the diagonal and participants
outside the universe never enter it, and without any compared pair it is
``None`` rather than zero. The typical size is the median of every eligible
attempt's size, not of the witnesses, which are the attempts that happened to
score highest. Both use ``statistics.median``: the mean of the two middle
values for an even count.

The color scale is specified here so that no client re-derives it. A score up
to the median is neutral (intensity 0.0); above it the intensity grows linearly
to 1.0 at a score of 1.0. With a median of exactly 1.0 the scale has no range:
every cell is neutral and the state says so. The raw score is always returned
next to the intensity.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence

from .projection import PairKey
from .types import ComparisonState, PairScoreInput, Problem, ProblemCell, ProblemReading, ScaleState


def median_score(scores: Iterable[float]) -> float | None:
    """Return the median of the compared pairs' scores.

    Args:
        scores: One score per compared pair.

    Returns:
        The median, or ``None`` when there is no score.
    """
    values = list(scores)
    return float(statistics.median(values)) if values else None


def typical_size(sizes: Iterable[int]) -> float | None:
    """Return the median size of the eligible attempts, in bytes.

    Args:
        sizes: One size per eligible attempt.

    Returns:
        The median, or ``None`` when there is no attempt.
    """
    values = list(sizes)
    return float(statistics.median(values)) if values else None


def scale_state(median: float | None) -> ScaleState:
    """Say what the color scale of a problem can show.

    Args:
        median: The problem's median score, ``None`` without compared pairs.

    Returns:
        ``NO_DATA`` without a median, ``NO_CONTRAST`` when it is 1.0 or more,
        ``CONTRAST`` otherwise.
    """
    if median is None:
        return ScaleState.NO_DATA
    return ScaleState.NO_CONTRAST if median >= 1 else ScaleState.CONTRAST


def scale_intensity(score: float, median: float | None) -> float:
    """Place a score on the color scale of its problem.

    Args:
        score: The raw score of a compared pair.
        median: The problem's median score, ``None`` without compared pairs.

    Returns:
        ``0.0`` (neutral) for a score up to the median, otherwise
        ``(score - median) / (1 - median)``, which is ``1.0`` at a score of 1.0.
    """
    if median is None or score <= median:
        return 0.0
    return (score - median) / (1 - median)


def read_problem(
    problem: Problem,
    *,
    selected: bool,
    pairs: Sequence[PairKey],
    scores: Mapping[PairKey, PairScoreInput],
    sizes: Iterable[int],
) -> ProblemReading:
    """Build the matrix and the statistics of one problem.

    Args:
        problem: The problem.
        selected: Whether it counts towards the aggregate and the groups.
        pairs: Every unordered pair of the universe, in display order.
        scores: The problem's scores by canonical pair, already projected.
        sizes: The sizes of the universe's eligible attempts on the problem.

    Returns:
        The reading. An unavailable problem has no cell and no statistic.
    """
    if not problem.available:
        return ProblemReading(
            problem_id=problem.problem_id,
            available=False,
            selected=False,
            median_score=None,
            typical_size_bytes=None,
            scale_state=ScaleState.NO_DATA,
            cells=(),
        )

    median = median_score(score.score for score in scores.values())
    cells: list[ProblemCell] = []
    for pair in pairs:
        score = scores.get(pair)
        if score is None:
            cells.append(ProblemCell(pair[0], pair[1], ComparisonState.NO_COMPARISON, None, 0.0, None, None))
            continue
        cells.append(
            ProblemCell(
                participant_low=pair[0],
                participant_high=pair[1],
                state=ComparisonState.COMPARED,
                score=score.score,
                intensity=scale_intensity(score.score, median),
                submission_low=score.submission_low,
                submission_high=score.submission_high,
            )
        )
    return ProblemReading(
        problem_id=problem.problem_id,
        available=True,
        selected=selected,
        median_score=median,
        typical_size_bytes=typical_size(sizes),
        scale_state=scale_state(median),
        cells=tuple(cells),
    )
