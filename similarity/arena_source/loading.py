#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Selection of pending Arena problem sets and loading of their submissions.

Pending work lives in PostgreSQL alone: a set is due while it is closed,
snapshotted and has no run row. Nothing is queued anywhere, so a set that
closed while the worker was down, or before the worker was ever deployed, is
found by the same query.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from shared.db_schema.arena import arena_problem_sets, arena_submissions
from similarity.arena_source.closure import (
    Closure,
    OriginRow,
    closed_and_snapshotted,
    has_no_run,
    origin_digest,
    read_closure,
)
from similarity.engine import SourceRecord
from similarity.sources import PendingGrouper

_SELECTION_MARK = "#"


def closure_identity(generation: str) -> str:
    """Return the closure part of a pending grouper's generation.

    A generation is the closure identity followed by a token unique to the
    selection that produced it. The token tells two analyses of the same
    closure apart; the closure identity is what is compared with the database.

    Args:
        generation: ``PendingGrouper.generation`` as built by this source.

    Returns:
        The closure identity.
    """
    return generation.rsplit(_SELECTION_MARK, 1)[0]


@dataclass(frozen=True, slots=True)
class Attempt:
    """What one load read, kept until its analysis is published or superseded.

    Attributes:
        pending: The selection the load was made for.
        closure: The closure read by the load.
        origins: Every loaded submission, by id.
        digest: Digest of ``origins``, compared again at publication.
        started_at: When the load ran.
    """

    pending: PendingGrouper
    closure: Closure
    origins: Mapping[str, OriginRow]
    digest: str
    started_at: datetime


async def select_pending(connection: AsyncConnection, *, now: datetime, limit: int) -> list[PendingGrouper]:
    """Find closed, snapshotted sets that have no run yet.

    Args:
        connection: Connection running the caller's transaction.
        now: The current instant.
        limit: The most sets to return.

    Returns:
        Due sets ordered by deadline and then id, oldest first.
    """
    if limit <= 0:
        return []
    set_ids = await connection.scalars(
        select(arena_problem_sets.c.id)
        .where(closed_and_snapshotted(now), has_no_run())
        .order_by(arena_problem_sets.c.deadline, arena_problem_sets.c.id)
        .limit(limit)
    )
    pending: list[PendingGrouper] = []
    for set_id in set_ids:
        closure = await read_closure(connection, set_id, now=now)
        if closure is not None:
            generation = f"{closure.identity}{_SELECTION_MARK}{secrets.token_hex(8)}"
            pending.append(PendingGrouper(grouper_id=set_id, generation=generation))
    return pending


async def load_attempt(
    connection: AsyncConnection, pending: PendingGrouper, *, now: datetime
) -> tuple[Attempt, list[SourceRecord]] | None:
    """Load every submission of a pending set in the caller's single snapshot.

    Args:
        connection: Connection running the caller's read-only transaction.
        pending: The selection to load.
        now: The current instant.

    Returns:
        The attempt and its records, or None when the set is no longer in the
        closure it was selected in.
    """
    closure = await read_closure(connection, pending.grouper_id, now=now)
    if closure is None or closure.identity != closure_identity(pending.generation):
        return None
    problem_ids = sorted(closure.available_problem_ids)
    origins: dict[str, OriginRow] = {}
    records: list[SourceRecord] = []
    if problem_ids:
        rows = await connection.execute(
            select(
                arena_submissions.c.id,
                arena_submissions.c.user_id,
                arena_submissions.c.problem_id,
                arena_submissions.c.language_id,
                arena_submissions.c.source_hash,
                arena_submissions.c.source_code,
            )
            .where(
                arena_submissions.c.problem_set_id == pending.grouper_id,
                arena_submissions.c.problem_id.in_(problem_ids),
            )
            .order_by(arena_submissions.c.id)
        )
        for row in rows:
            origins[row.id] = OriginRow(row.id, row.user_id, row.problem_id, row.language_id, row.source_hash)
            records.append(
                SourceRecord(
                    grouper_id=pending.grouper_id,
                    participant_id=row.user_id,
                    problem_id=row.problem_id,
                    language_id=row.language_id,
                    submission_id=row.id,
                    source_code=row.source_code,
                )
            )
    attempt = Attempt(
        pending=pending,
        closure=closure,
        origins=MappingProxyType(origins),
        digest=origin_digest(list(origins.values())),
        started_at=now,
    )
    return attempt, records
