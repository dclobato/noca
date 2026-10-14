#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The single entry point of the similarity reading.

``read_similarity`` projects stored scores onto the participants the caller
passes and onto three reading parameters. It is pure: no database, engine,
clock, network or global configuration, so the same arguments always give the
same reading and changing a parameter never triggers an analysis.

The caller supplies a coherent universe (who exists now, which problems the
grouper has, the stored scores, the sizes of the eligible attempts) and stays
responsible for authorization. One call reads one grouper.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

from .aggregation import aggregate_pairs, count_pairs
from .groups import form_groups
from .parameters import normalize_parameters
from .problem_statistics import read_problem
from .projection import PairKey, canonical_pair, order_participants, order_problems, project_scores, project_sizes
from .types import AttemptSize, PairScoreInput, Participant, Problem, RequestedParameters, SimilarityReading


class _PairIdentified(Protocol):
    """Anything identified by a canonical pair of participants."""

    @property
    def participant_low(self) -> str: ...
    @property
    def participant_high(self) -> str: ...


def index_by_pair[Item: _PairIdentified](items: Iterable[Item]) -> dict[PairKey, Item]:
    """Index cells, aggregate pairs or edges by their canonical pair.

    Look an entry up with ``canonical_pair(a, b)``; the matrices are symmetric,
    so the order of ``a`` and ``b`` does not matter.

    Args:
        items: Entries that carry ``participant_low`` and ``participant_high``.

    Returns:
        The entries by ``(participant_low, participant_high)``.
    """
    return {(item.participant_low, item.participant_high): item for item in items}


def read_similarity(
    *,
    participants: Iterable[Participant],
    problems: Iterable[Problem],
    scores: Iterable[PairScoreInput],
    attempt_sizes: Iterable[AttemptSize] = (),
    requested: RequestedParameters | None = None,
) -> SimilarityReading:
    """Read the stored scores of one grouper for a universe and parameters.

    Args:
        participants: The current universe, including participants without any
            submission. Scores of anyone else are ignored.
        problems: Every problem of the grouper, purged ones marked unavailable.
        scores: The stored score of each problem and pair.
        attempt_sizes: The size of each eligible attempt, for the typical size.
        requested: The reading parameters; ``None`` is every default.

    Returns:
        The effective parameters, the display order, one matrix with statistics
        per problem, the aggregate matrix and the groups.

    Raises:
        ReadingParameterError: If a parameter is not acceptable.
        ValueError: If the universe, the scores or the sizes are incoherent.
    """
    ordered_participants = order_participants(participants)
    ordered_problems = order_problems(problems)
    parameters = normalize_parameters(ordered_problems, requested)
    projected = project_scores(ordered_participants, ordered_problems, scores)
    sizes = project_sizes(ordered_participants, ordered_problems, attempt_sizes)

    counts = count_pairs(parameters.selected_problems, projected, parameters.threshold)
    groups, order = form_groups(ordered_participants, counts, parameters.minimum_problems, projected)
    pairs = [canonical_pair(first, second) for index, first in enumerate(order) for second in order[index + 1 :]]

    selected = set(parameters.selected_problems)
    problem_readings = tuple(
        read_problem(
            problem,
            selected=problem.problem_id in selected,
            pairs=pairs,
            scores=projected.get(problem.problem_id, {}),
            sizes=sizes.get(problem.problem_id, ()),
        )
        for problem in ordered_problems
    )
    return SimilarityReading(
        parameters=parameters,
        participants=order,
        problems=problem_readings,
        aggregate=aggregate_pairs(pairs, counts),
        groups=groups,
    )
