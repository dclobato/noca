#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Pure reading of stored similarity scores: recurrence, groups and context.

The second layer of the similarity report. It takes the scores the engine
produced, the participants that exist now and three reading parameters, and
returns the aggregate matrix, the groups with the edges that support them, one
matrix with statistics per problem, and a single display order. It imports only
the standard library; Arena and Web adapt their own records to its types.
"""

from __future__ import annotations

from .languages import SUPPORTED_LANGUAGE_IDS
from .parameters import (
    INVALID_MINIMUM_PROBLEMS,
    INVALID_THRESHOLD,
    MINIMUM_PROBLEMS_FLOOR,
    UNKNOWN_PROBLEM,
    ReadingParameterError,
    automatic_minimum_problems,
    normalize_parameters,
)
from .problem_statistics import scale_intensity
from .projection import canonical_pair
from .reading import index_by_pair, read_similarity
from .types import (
    DEFAULT_THRESHOLD,
    AggregatePair,
    AttemptSize,
    ComparisonState,
    EdgeEvidence,
    EffectiveParameters,
    Group,
    MinimumProblemsMode,
    PairScoreInput,
    Participant,
    Problem,
    ProblemCell,
    ProblemReading,
    RequestedParameters,
    ScaleState,
    SimilarityReading,
    SupportEdge,
)

__all__ = [
    "SUPPORTED_LANGUAGE_IDS",
    "DEFAULT_THRESHOLD",
    "INVALID_MINIMUM_PROBLEMS",
    "INVALID_THRESHOLD",
    "MINIMUM_PROBLEMS_FLOOR",
    "UNKNOWN_PROBLEM",
    "AggregatePair",
    "AttemptSize",
    "ComparisonState",
    "EdgeEvidence",
    "EffectiveParameters",
    "Group",
    "MinimumProblemsMode",
    "PairScoreInput",
    "Participant",
    "Problem",
    "ProblemCell",
    "ProblemReading",
    "ReadingParameterError",
    "RequestedParameters",
    "ScaleState",
    "SimilarityReading",
    "SupportEdge",
    "automatic_minimum_problems",
    "canonical_pair",
    "index_by_pair",
    "normalize_parameters",
    "read_similarity",
    "scale_intensity",
]
