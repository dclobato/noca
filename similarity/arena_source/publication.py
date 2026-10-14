#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Atomic publication of an Arena similarity analysis.

The analysis runs outside any transaction, so by the time it ends the set may
have been reopened, closed again, deleted, or have lost an account or a
problem. Publication therefore proves, inside one short transaction, that the
set is still in the closure that was analysed and still holds exactly the
submissions that were loaded, and only then writes the run and all its pairs.
Either everything is committed or nothing is.

Lock order, the same as every other writer of this data:

  1. ``arena:derived-data``, which reopening, snapshotting, account deletion,
     problem purge and set deletion all take first;
  2. the problems, then the users, then the set row -- the order submission
     creation uses, the one writer that does not take the derived-data lock;
  3. the witness submissions.

The row locks are taken before any insert so the foreign-key checks find them
already held. No lock is taken while the engine runs.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncConnection

from shared.db_schema.arena import (
    arena_problems,
    arena_similarity_pairs,
    arena_similarity_runs,
    arena_submissions,
    arena_users,
)
from shared.services.arena_account_lifecycle import lock_arena_derived_data
from similarity.arena_source.closure import origin_digest, read_closure, read_origins
from similarity.arena_source.loading import Attempt
from similarity.arena_source.validation import failure_diagnostic, unsupported_submission_count, validate_result
from similarity.engine import AnalysisResult, SimilarityEngineError

STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"


async def _key_share(connection: AsyncConnection, table: Table, ids: set[str]) -> None:
    """Take the lock a foreign-key check needs on each row, in id order."""
    if ids:
        await connection.execute(
            select(table.c.id)
            .where(table.c.id.in_(sorted(ids)))
            .order_by(table.c.id)
            .with_for_update(key_share=True, read=True)
        )


async def _still_current(connection: AsyncConnection, attempt: Attempt, *, now: datetime) -> bool:
    """Lock the set and tell whether it is still what the attempt loaded."""
    closure = await read_closure(connection, attempt.closure.problem_set_id, now=now, lock=True)
    if closure is None or closure.identity != attempt.closure.identity:
        return False
    published = await connection.scalar(
        select(arena_similarity_runs.c.problem_set_id).where(
            arena_similarity_runs.c.problem_set_id == attempt.closure.problem_set_id
        )
    )
    if published is not None:
        return False
    return origin_digest(await read_origins(connection, closure)) == attempt.digest


def _run_row(attempt: Attempt, *, status: str, now: datetime) -> dict[str, object]:
    return {
        "problem_set_id": attempt.closure.problem_set_id,
        "status": status,
        "generation": attempt.closure.identity,
        "membership_frozen_at": attempt.closure.membership_frozen_at,
        "started_at": attempt.started_at,
        "finished_at": now,
        "analyzed_submission_count": len(attempt.origins),
        "unsupported_submission_count": 0,
        "uncomparable_submission_count": 0,
    }


async def publish_completed(
    connection: AsyncConnection, attempt: Attempt, result: AnalysisResult, *, now: datetime
) -> bool:
    """Store a completed run and all its pairs in the caller's transaction.

    Args:
        connection: Connection running the caller's transaction; the caller
            commits, and any exception must roll it back.
        attempt: The load the result was computed from.
        result: The engine's complete result.
        now: The current instant.

    Returns:
        False, with nothing written, when the set left the analysed closure,
        its submissions changed, or a run is already published.

    Raises:
        InvalidAnalysisResultError: When the result does not describe the
            loaded submissions. Nothing is written.
    """
    validate_result(attempt, result)
    await lock_arena_derived_data(connection)
    await _key_share(connection, arena_problems, {pair.problem_id for pair in result.pairs})
    await _key_share(
        connection,
        arena_users,
        {participant for pair in result.pairs for participant in (pair.participant_low, pair.participant_high)},
    )
    if not await _still_current(connection, attempt, now=now):
        return False
    await _key_share(
        connection,
        arena_submissions,
        {witness for pair in result.pairs for witness in (pair.submission_low, pair.submission_high)},
    )
    run = _run_row(attempt, status=STATUS_COMPLETED, now=now)
    run.update(
        dolos_version=result.engine.dolos_version,
        engine_adapter_version=result.engine.adapter_version,
        engine_parameters=dict(result.engine.parameters),
        unsupported_submission_count=len(result.unsupported_submission_ids),
        uncomparable_submission_count=len(result.uncomparable_submission_ids),
    )
    await connection.execute(arena_similarity_runs.insert().values(**run))
    if result.pairs:
        await connection.execute(
            arena_similarity_pairs.insert(),
            [
                {
                    "problem_set_id": attempt.closure.problem_set_id,
                    "problem_id": pair.problem_id,
                    "user_low_id": pair.participant_low,
                    "user_high_id": pair.participant_high,
                    "score": pair.score,
                    "submission_low_id": pair.submission_low,
                    "submission_high_id": pair.submission_high,
                }
                for pair in result.pairs
            ],
        )
    return True


async def publish_failed(
    connection: AsyncConnection, attempt: Attempt, error: SimilarityEngineError, *, now: datetime
) -> bool:
    """Store a failed run, with no pair, in the caller's transaction.

    A failure is recorded only for the closure and the submissions that were
    actually analysed. When either changed meanwhile the failure says nothing
    about the current closure, so it is dropped and the set stays due.

    Args:
        connection: Connection running the caller's transaction; the caller commits.
        attempt: The load whose analysis failed.
        error: The typed engine failure.
        now: The current instant.

    Returns:
        False, with nothing written, when the set left the analysed closure,
        its submissions changed, or a run is already published.
    """
    await lock_arena_derived_data(connection)
    if not await _still_current(connection, attempt, now=now):
        return False
    code, message = failure_diagnostic(error)
    run = _run_row(attempt, status=STATUS_FAILED, now=now)
    # No result exists to report what was set aside, but the unsupported
    # submissions follow from the load. Uncomparable ones are only known after
    # Dolos ran, so that count stays zero on a failed run.
    run.update(
        failure_code=code,
        failure_message=message,
        unsupported_submission_count=unsupported_submission_count(attempt),
    )
    await connection.execute(arena_similarity_runs.insert().values(**run))
    return True
