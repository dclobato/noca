#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The one place the worker's data sources are registered.

Adding a source (the Web contest source arrives with its own issue) means adding
it here. Neither the engine, the loop nor the aggregation changes.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine

from similarity.arena_source import ArenaSimilaritySource
from similarity.sources import SimilaritySource


def build_sources(engine: AsyncEngine) -> tuple[SimilaritySource, ...]:
    """Build the registered sources, in the order the loop rotates over them.

    Args:
        engine: Engine of the database that holds the source schemas.

    Returns:
        The sources. Today only the Arena source.
    """
    return (ArenaSimilaritySource(engine),)
