#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Project stored similarity scores onto the class's current roster.

One response reads one roster. No transaction-wide snapshot is configured, so
coherence is by construction: the roster is read in a single statement and its
result is the universe of the whole response. Every other statement reads data
that does not depend on enrolment (stored pairs, attempt sizes), loads it
without a roster filter, and is narrowed in Python to that same universe before
the shared reading runs. A concurrent enrolment change can therefore never make
participants, scores, medians, sizes and groups disagree inside one response.

Nothing is persisted and the engine never runs.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.similarity_report.models import ReportScope, ReportState, SimilarityReport
from shared.db_schema.arena import arena_similarity_pairs, arena_submissions, arena_users
from shared.services.arena_query_helpers import active_class_members_subquery
from shared.services.similarity_reading import (
    SUPPORTED_LANGUAGE_IDS,
    AttemptSize,
    PairScoreInput,
    Participant,
    Problem,
    RequestedParameters,
    read_similarity,
)


async def read_roster(session: AsyncSession, class_id: str) -> dict[str, str]:
    """Read the class's active members with one statement.

    Args:
        session: Active database session.
        class_id: The class.

    Returns:
        Display name by user id, for the members active at this read.
    """
    active = active_class_members_subquery().subquery()
    rows = await session.execute(
        select(arena_users.c.id, arena_users.c.nome)
        .select_from(active.join(arena_users, active.c.user_id == arena_users.c.id))
        .where(active.c.class_id == class_id)
    )
    return {user_id: name for user_id, name in rows}


def reading_problems(scope: ReportScope) -> list[Problem]:
    """Describe the frozen composition as shared reading problems.

    Args:
        scope: The authorized scope.

    Returns:
        One problem per frozen entry; a purged one is marked unavailable and is
        keyed by its historical key, never by an invented score.
    """
    return [
        Problem(
            problem_id=row.reading_id,
            sort_key=f"{row.arena_number:012d}",
            available=row.available,
        )
        for row in scope.composition
    ]


async def build_report(
    session: AsyncSession,
    scope: ReportScope,
    requested: RequestedParameters,
    *,
    roster: dict[str, str] | None = None,
) -> SimilarityReport:
    """Read a scope against the current roster for the requested parameters.

    Args:
        session: Active database session (read-only).
        scope: The authorized scope from ``load_report_scope``.
        requested: Parameters as the URL asked for them.
        roster: An already-read roster to reuse, so a caller that needs the same
            universe for another purpose reads it once.

    Returns:
        The report; ``reading`` is ``None`` unless the scope is available.

    Raises:
        ReadingParameterError: If a parameter is not acceptable.
    """
    if scope.state is not ReportState.AVAILABLE:
        return SimilarityReport(scope=scope, reading=None, names={})
    members = roster if roster is not None else await read_roster(session, scope.class_id)
    available = {row.problem_id for row in scope.composition if row.problem_id is not None}

    pair_rows = await session.execute(
        select(
            arena_similarity_pairs.c.problem_id,
            arena_similarity_pairs.c.user_low_id,
            arena_similarity_pairs.c.user_high_id,
            arena_similarity_pairs.c.score,
            arena_similarity_pairs.c.submission_low_id,
            arena_similarity_pairs.c.submission_high_id,
        ).where(arena_similarity_pairs.c.problem_set_id == scope.set_id)
    )
    scores = [
        PairScoreInput(problem_id, low, high, float(score), submission_low, submission_high)
        for problem_id, low, high, score, submission_low, submission_high in pair_rows
        if low in members and high in members and problem_id in available
    ]

    # Every eligible attempt of the roster, not only the witnesses: the typical
    # size describes the problem, so it must not follow the winning pairs.
    size_rows = await session.execute(
        select(
            arena_submissions.c.problem_id,
            arena_submissions.c.user_id,
            arena_submissions.c.source_size_bytes,
        ).where(
            arena_submissions.c.problem_set_id == scope.set_id,
            arena_submissions.c.language_id.in_(SUPPORTED_LANGUAGE_IDS),
            arena_submissions.c.problem_id.in_(available),
        )
    )
    sizes = [
        AttemptSize(problem_id, user_id, int(size)) for problem_id, user_id, size in size_rows if user_id in members
    ]

    participants = [Participant(user_id, sort_key=name.casefold()) for user_id, name in members.items()]
    reading = read_similarity(
        participants=participants,
        problems=reading_problems(scope),
        scores=scores,
        attempt_sizes=sizes,
        requested=requested,
    )
    edge_witnesses = {
        submission_id
        for group in reading.groups
        for edge in group.edges
        for item in edge.evidence
        for submission_id in (item.submission_low, item.submission_high)
    }
    times: dict[str, datetime] = {}
    if edge_witnesses:
        rows = await session.execute(
            select(arena_submissions.c.id, arena_submissions.c.created_at).where(
                arena_submissions.c.id.in_(edge_witnesses)
            )
        )
        times = {submission_id: created_at for submission_id, created_at in rows}
    return SimilarityReport(scope=scope, reading=reading, names=dict(members), submission_times=times)
