#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Arena source of the similarity worker.

The only part of the ``similarity`` package that knows the Arena schema. It
depends on ``shared`` and SQLAlchemy; ``similarity.engine`` does not, and
nothing here is imported by the engine.
"""

from similarity.arena_source.loading import closure_identity
from similarity.arena_source.source import ArenaSimilaritySource, AttemptInProgressError
from similarity.arena_source.validation import InvalidAnalysisResultError

__all__ = [
    "ArenaSimilaritySource",
    "AttemptInProgressError",
    "InvalidAnalysisResultError",
    "closure_identity",
]
