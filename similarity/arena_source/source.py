#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Arena data source of the similarity worker.

Groupers are Arena problem sets and participants are Arena users. The source
uses SQLAlchemy Core over the shared schema and imports nothing from the Arena
application.

Between ``load`` and publication the source remembers, per problem set, what
the load read. That memory is what publication compares the database with. It
is bound to the exact ``PendingGrouper`` that was loaded: every selection
carries its own token, so a result or failure from an analysis that was since
superseded by a newer load can never be published against the newer load. No
state is persisted while an analysis runs; a crash leaves the set due.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from similarity.arena_source.loading import Attempt, load_attempt, select_pending
from similarity.arena_source.publication import publish_completed, publish_failed
from similarity.engine import AnalysisResult, SimilarityEngineError, SourceRecord
from similarity.sources import PendingGrouper

logger = logging.getLogger(__name__)


class AttemptInProgressError(RuntimeError):
    """The same pending grouper was loaded twice without publishing in between."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ArenaSimilaritySource:
    """Selection, loading and publication for closed Arena problem sets.

    Attributes:
        name: The source's stable name.
    """

    name = "arena"

    def __init__(self, engine: AsyncEngine, *, clock: Callable[[], datetime] = _utcnow) -> None:
        """Bind the source to a database.

        Args:
            engine: Engine of the database that holds the Arena schema.
            clock: Returns the current aware UTC instant.
        """
        self._engine = engine
        self._clock = clock
        self._attempts: dict[str, Attempt] = {}

    async def _snapshot(self, connection: AsyncConnection) -> AsyncConnection:
        """Make the connection's next transaction read one database snapshot."""
        if connection.dialect.name == "postgresql":
            return await connection.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        return connection

    async def select_pending(self, limit: int) -> Sequence[PendingGrouper]:
        """Find closed, snapshotted problem sets with no published analysis.

        Args:
            limit: The most sets to return.

        Returns:
            Due sets ordered by deadline and then id. A set whose analysis was
            published as failed is not due again.
        """
        async with self._engine.connect() as connection, connection.begin():
            return await select_pending(connection, now=self._clock(), limit=limit)

    async def load(self, pending: PendingGrouper) -> Sequence[SourceRecord]:
        """Load every submission tied to a set and to its frozen problems.

        The closure, the submissions and their digest are read in one database
        snapshot, and no lock outlives the call. A newer selection of the same
        set replaces what an older, unpublished one loaded.

        Args:
            pending: The set to load, as returned by ``select_pending``.

        Returns:
            One record per submission, whatever its verdict, language or the
            submitter's enrolment. Empty when the set is no longer in the
            selected closure; publication then stores nothing.

        Raises:
            AttemptInProgressError: When this exact pending grouper is already
                loaded and not yet published.
        """
        current = self._attempts.get(pending.grouper_id)
        if current is not None and current.pending == pending:
            raise AttemptInProgressError("This pending grouper is already loaded; select it again to retry.")
        async with self._engine.connect() as raw_connection:
            connection = await self._snapshot(raw_connection)
            async with connection.begin():
                loaded = await load_attempt(connection, pending, now=self._clock())
        if loaded is None:
            self._attempts.pop(pending.grouper_id, None)
            logger.info("similarity.arena.load_stale problem_set=%s", pending.grouper_id)
            return ()
        attempt, records = loaded
        self._attempts[pending.grouper_id] = attempt
        logger.info("similarity.arena.loaded problem_set=%s submissions=%d", pending.grouper_id, len(records))
        return records

    def _take(self, pending: PendingGrouper) -> Attempt | None:
        """Remove and return the attempt of exactly this pending grouper."""
        attempt = self._attempts.get(pending.grouper_id)
        if attempt is None or attempt.pending != pending:
            return None
        del self._attempts[pending.grouper_id]
        return attempt

    async def publish_result(self, pending: PendingGrouper, result: AnalysisResult) -> bool:
        """Store a completed run and all its pairs in one transaction.

        Args:
            pending: The set the result was computed for.
            result: The engine's complete result.

        Returns:
            False, with nothing stored, when the set left the analysed closure,
            its submissions changed, a run already exists, or this pending
            grouper has no live load. The set stays due unless a run exists.

        Raises:
            InvalidAnalysisResultError: When the result does not describe the
                loaded submissions. Nothing is stored and the set stays due.
        """
        attempt = self._take(pending)
        if attempt is None:
            return False
        async with self._engine.connect() as connection, connection.begin():
            stored = await publish_completed(connection, attempt, result, now=self._clock())
        logger.info(
            "similarity.arena.published problem_set=%s stored=%s pairs=%d",
            pending.grouper_id,
            stored,
            len(result.pairs),
        )
        return stored

    async def publish_failure(self, pending: PendingGrouper, error: SimilarityEngineError) -> bool:
        """Record a failed run, with no pair, in one transaction.

        Args:
            pending: The set whose analysis failed.
            error: The typed engine failure.

        Returns:
            False, with nothing stored, when the set left the analysed closure,
            its submissions changed, a run already exists, or this pending
            grouper has no live load.
        """
        attempt = self._take(pending)
        if attempt is None:
            return False
        async with self._engine.connect() as connection, connection.begin():
            stored = await publish_failed(connection, attempt, error, now=self._clock())
        logger.info(
            "similarity.arena.failure problem_set=%s stored=%s code=%s",
            pending.grouper_id,
            stored,
            type(error).__name__,
        )
        return stored
