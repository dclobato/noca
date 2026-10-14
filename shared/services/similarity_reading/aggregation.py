#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Recurrence of a pair across the selected problems.

``C(a, b)`` is the number of selected problems on which the pair was compared
and scored at least the threshold. Each problem adds at most one. The raw
score is compared with the threshold as it is, inclusively, with no rounding.

A pair compared on some selected problem and never reaching the threshold has
a count of zero. A pair compared on none of them has no count at all. The two
are kept apart.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .projection import PairKey, ProjectedScores
from .types import AggregatePair, ComparisonState


@dataclass(frozen=True, slots=True)
class PairCount:
    """The recurrence of one compared pair.

    Attributes:
        compared_problems: Selected problems where the pair was compared.
        matched_problems: Those where it reached the threshold, in problem
            order.
    """

    compared_problems: int
    matched_problems: tuple[str, ...]

    @property
    def count(self) -> int:
        """Return ``C(a, b)``."""
        return len(self.matched_problems)


def count_pairs(
    selected_problems: Sequence[str],
    scores: ProjectedScores,
    threshold: float,
) -> dict[PairKey, PairCount]:
    """Count, for each compared pair, the selected problems at the threshold.

    Args:
        selected_problems: The selection, in problem order.
        scores: The projected scores by problem and canonical pair.
        threshold: The inclusive threshold on the raw score.

    Returns:
        One entry per pair compared on at least one selected problem. A pair
        absent from the result has no comparison.
    """
    compared: dict[PairKey, int] = {}
    matched: dict[PairKey, list[str]] = {}
    for problem_id in selected_problems:
        for pair, score in scores[problem_id].items():
            compared[pair] = compared.get(pair, 0) + 1
            if score.score >= threshold:
                matched.setdefault(pair, []).append(problem_id)
    return {pair: PairCount(total, tuple(matched.get(pair, ()))) for pair, total in compared.items()}


def aggregate_pairs(pairs: Sequence[PairKey], counts: dict[PairKey, PairCount]) -> tuple[AggregatePair, ...]:
    """Lay the counts out over every pair of the universe.

    Args:
        pairs: Every unordered pair of the universe, in display order.
        counts: The result of ``count_pairs``.

    Returns:
        One entry per pair, with an explicit state.
    """
    aggregate: list[AggregatePair] = []
    for pair in pairs:
        counted = counts.get(pair)
        if counted is None:
            aggregate.append(AggregatePair(pair[0], pair[1], ComparisonState.NO_COMPARISON, None, 0, ()))
            continue
        aggregate.append(
            AggregatePair(
                participant_low=pair[0],
                participant_high=pair[1],
                state=ComparisonState.COMPARED,
                count=counted.count,
                compared_problems=counted.compared_problems,
                matched_problems=counted.matched_problems,
            )
        )
    return tuple(aggregate)
