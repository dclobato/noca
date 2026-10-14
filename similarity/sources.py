#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The contract between a data source and the similarity engine.

A source is everything domain-specific: which groupers are due, which
submissions belong to them, and where results are stored. The engine and the
worker that drives it see only this protocol, so a second source is added
without touching either.

This module defines the contract alone. It holds no implementation and no
loop.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from similarity.engine import AnalysisResult, SimilarityEngineError, SourceRecord


class InvalidAnalysisResultError(ValueError):
    """The engine result does not describe the submissions a source loaded.

    A source raises it from ``publish_result`` when a result contradicts what
    it handed to the engine. That is a breach of the engine contract, not a
    stale analysis: nothing is stored and the grouper stays due, so the caller
    must neither record it as a failed analysis nor retry it in a tight loop.
    """


@dataclass(frozen=True, slots=True)
class PendingGrouper:
    """A grouper whose analysis is due.

    Attributes:
        grouper_id: The grouper, in the string form its records will carry.
        generation: Opaque identity of the state the grouper was selected in.
            The source compares it again when publishing, so a result computed
            for a state that has since been replaced is discarded rather than
            stored.
    """

    grouper_id: str
    generation: str


@runtime_checkable
class SimilaritySource(Protocol):
    """Selection, loading and publication for one kind of grouper."""

    @property
    def name(self) -> str:
        """A short stable name for logs and for telling sources apart."""
        ...

    async def select_pending(self, limit: int) -> Sequence[PendingGrouper]:
        """Find groupers that are final and have no published analysis.

        Args:
            limit: The most groupers to return.

        Returns:
            Due groupers in a stable order, oldest first. An analysis that
            was published as failed is not due again.
        """
        ...

    async def load(self, pending: PendingGrouper) -> Sequence[SourceRecord]:
        """Load every submission of a grouper as neutral records.

        Every attempt is returned, whatever its verdict or language and
        whoever submitted it: the engine sets unsupported languages aside
        itself, and readers apply their own filters later.

        Args:
            pending: The grouper to load.

        Returns:
            One record per submission, all carrying ``pending.grouper_id``.
        """
        ...

    async def publish_result(self, pending: PendingGrouper, result: AnalysisResult) -> bool:
        """Store a complete analysis atomically.

        Args:
            pending: The grouper the result was computed for.
            result: The engine's complete result.

        Returns:
            False when the grouper is no longer in the selected generation;
            nothing is stored then and the grouper stays due.

        Raises:
            InvalidAnalysisResultError: When the result does not describe what
                was loaded. Nothing is stored and the grouper stays due.
        """
        ...

    async def publish_failure(self, pending: PendingGrouper, error: SimilarityEngineError) -> bool:
        """Record that the analysis of a grouper failed, with no pair.

        Args:
            pending: The grouper whose analysis failed.
            error: The typed engine failure. Its message is safe to store.

        Returns:
            False when the grouper is no longer in the selected generation;
            nothing is stored then.
        """
        ...
