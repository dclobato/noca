#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Who may read a problem set's similarity report and what it can show.

Authorization and readiness are separate. Authorization is checked on every
request and never from stored results: the set exists, belongs to the class in
the URL (also for an admin), the viewer manages that class, and the deadline has
elapsed. Only then is the stored run consulted, and a closed set whose snapshot
or analysis is not there yet is a state to explain, not an error.

Functions take an explicit ``AsyncSession``, never write and never commit.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    _assert_teacher,
    _load_set_and_class,
)
from arena.services.similarity_report.models import (
    AnalysisInfo,
    FrozenProblemRow,
    ReportScope,
    ReportState,
    UnsupportedLanguage,
)
from shared.db_datetime import as_utc
from shared.db_schema import languages as languages_table
from shared.db_schema.arena import (
    arena_problem_set_membership_snapshots,
    arena_similarity_pairs,
    arena_similarity_runs,
    arena_submissions,
)
from shared.enumerations import ArenaRole
from shared.services.similarity_reading import SUPPORTED_LANGUAGE_IDS


async def load_report_scope(
    session: AsyncSession,
    *,
    actor_id: str,
    actor_role: ArenaRole,
    class_id: str,
    set_id: str,
    now: datetime,
) -> ReportScope:
    """Authorize a viewer for a problem set's report and describe what is stored.

    Args:
        session: Active database session (read-only).
        actor_id: ID of the requesting teacher or admin.
        actor_role: Role of the requesting user.
        class_id: Class named by the URL; the set must belong to it.
        set_id: UUID of the problem set.
        now: The current instant.

    Returns:
        The scope with its state, frozen composition and stored analysis.

    Raises:
        ArenaProblemSetNotFoundError: If the set does not exist, belongs to
            another class (admin included) or has no elapsed deadline.
        ArenaProblemSetPermissionError: If the actor neither teaches the class
            nor is an admin.
    """
    problem_set, arena_class = await _load_set_and_class(session, set_id)
    if problem_set.class_id != class_id:
        raise ArenaProblemSetNotFoundError("Problem set does not exist.")
    _assert_teacher(arena_class, actor_id=actor_id, actor_role=actor_role)
    if problem_set.deadline is None or as_utc(problem_set.deadline) > as_utc(now):
        raise ArenaProblemSetNotFoundError("The similarity report is not available for an open problem set.")

    composition = await _load_composition(session, set_id)
    run = (
        await session.execute(select(arena_similarity_runs).where(arena_similarity_runs.c.problem_set_id == set_id))
    ).one_or_none()
    frozen = problem_set.membership_frozen_at
    stale = run is not None and (frozen is None or as_utc(run.membership_frozen_at) != as_utc(frozen))
    if frozen is None or run is None or stale:
        return ReportScope(set_id, class_id, problem_set.name, ReportState.AWAITING_ANALYSIS, composition, None)

    pair_count = int(
        await session.scalar(
            select(func.count())
            .select_from(arena_similarity_pairs)
            .where(arena_similarity_pairs.c.problem_set_id == set_id)
        )
        or 0
    )
    unsupported = await _load_unsupported_languages(session, set_id, composition)
    analysis = AnalysisInfo(
        status=run.status,
        finished_at=as_utc(run.finished_at),
        dolos_version=run.dolos_version,
        analyzed_submission_count=run.analyzed_submission_count,
        unsupported_submission_count=run.unsupported_submission_count,
        failure_code=run.failure_code,
        pair_count=pair_count,
        unsupported_languages=unsupported,
    )
    if run.status != "completed":
        state = ReportState.UNAVAILABLE
    elif pair_count == 0:
        state = ReportState.EMPTY
    else:
        state = ReportState.AVAILABLE
    return ReportScope(set_id, class_id, problem_set.name, state, composition, analysis)


async def _load_unsupported_languages(
    session: AsyncSession, set_id: str, composition: tuple[FrozenProblemRow, ...]
) -> tuple[UnsupportedLanguage, ...]:
    """List the unsupported languages of the analysed set, with their submission counts.

    The scope is the one the worker loads: submissions tied to the set, on a
    problem of the frozen composition that still exists, whatever the verdict or
    the enrolment of the author.
    """
    available = [row.problem_id for row in composition if row.problem_id is not None]
    if not available:
        return ()
    count = func.count().label("total")
    rows = await session.execute(
        select(arena_submissions.c.language_id, languages_table.c.name, count)
        .select_from(
            arena_submissions.outerjoin(languages_table, arena_submissions.c.language_id == languages_table.c.id)
        )
        .where(
            arena_submissions.c.problem_set_id == set_id,
            arena_submissions.c.problem_id.in_(available),
            arena_submissions.c.language_id.not_in(SUPPORTED_LANGUAGE_IDS),
        )
        .group_by(arena_submissions.c.language_id, languages_table.c.name)
        .order_by(count.desc(), languages_table.c.name, arena_submissions.c.language_id)
    )
    return tuple(UnsupportedLanguage(language_id, name or language_id, int(total)) for language_id, name, total in rows)


async def _load_composition(session: AsyncSession, set_id: str) -> tuple[FrozenProblemRow, ...]:
    """Read the frozen composition of a set, in display order."""
    table = arena_problem_set_membership_snapshots
    rows = await session.execute(
        select(table.c.snapshot_problem_key, table.c.problem_id, table.c.arena_number, table.c.title)
        .where(table.c.problem_set_id == set_id)
        .order_by(table.c.arena_number, table.c.snapshot_problem_key)
    )
    return tuple(FrozenProblemRow(key, problem_id, number, title) for key, problem_id, number, title in rows)
