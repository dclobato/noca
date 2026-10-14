#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authorize a submission page reached from the similarity pair screen.

The detail page, the source download and the feedback forms accept the
similarity back-context only after the pair it names is revalidated against
stored data: the report is available to this viewer for this class and set, both
participants are in the roster read now, and the submission is one of the two
witnesses the pair row points at. A context that fails is a 404, the same answer
as any other unauthorized submission, so an old URL cannot reopen the evidence of
a student who left the roster or of a reopened list.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.routes.submission_report_context import (
    SIMILARITY_PAIR_BACK_CONTEXT,
    SimilarityReturn,
    read_similarity_return,
)
from arena.services.arena_problem_set_service import ArenaProblemSetServiceError
from arena.services.similarity_report.availability import load_report_scope
from arena.services.similarity_report.pair import EVIDENCE_GONE, SimilarityPairNotFoundError, resolve_stored_pair
from arena.services.similarity_report.reading import read_roster
from shared.db_schema.arena import arena_problem_sets, arena_submissions


async def authorize_similarity_context(
    request: Request,
    session: AsyncSession,
    *,
    viewer: ArenaUser,
    back_context: str | None,
    class_id: str | None,
    set_id: str | None,
    problem_id: str,
    submission_id: str,
    owner_id: str,
) -> SimilarityReturn | None:
    """Validate the similarity context of a submission request, if it has one.

    Args:
        request: Current request; the peer and reading parameters come from it.
        session: Active database session (read-only).
        viewer: The authenticated user.
        back_context: The ``back_context`` the request carried.
        class_id: Class of the submission's persisted problem set, ``None`` for
            a private submission.
        set_id: The submission's persisted problem set, ``None`` when private.
        problem_id: The submission's own problem.
        submission_id: The submission being opened.
        owner_id: The submission's author.

    Returns:
        The validated context, or ``None`` when the request does not use the
        similarity context.

    Raises:
        HTTPException: 404 when the context is incomplete or fails validation.
    """
    if back_context != SIMILARITY_PAIR_BACK_CONTEXT:
        return None
    context = await read_similarity_return(request)
    if context is None or class_id is None or set_id is None:
        raise HTTPException(status_code=404, detail=EVIDENCE_GONE)
    try:
        scope = await load_report_scope(
            session,
            actor_id=viewer.id,
            actor_role=viewer.role,
            class_id=class_id,
            set_id=set_id,
            now=datetime.now(UTC),
        )
        roster = await read_roster(session, class_id)
        pair = await resolve_stored_pair(
            session,
            scope,
            roster=roster,
            problem_id=problem_id,
            user_a=owner_id,
            user_b=context.peer_user_id,
        )
    except (ArenaProblemSetServiceError, SimilarityPairNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=EVIDENCE_GONE) from exc
    if submission_id not in (pair.left.submission_id, pair.right.submission_id):
        raise HTTPException(status_code=404, detail=EVIDENCE_GONE)
    return context


async def authorize_similarity_context_for_submission(
    request: Request,
    session: AsyncSession,
    *,
    viewer: ArenaUser,
    back_context: str | None,
    submission_id: str,
) -> SimilarityReturn | None:
    """Revalidate the similarity context of a mutating request from the persisted submission.

    The feedback forms are submitted long after the page that carried them was
    rendered; a participant may have left the roster or the list may have been
    reopened in between. Every identifier is read from the submission, never
    from the form, and a failing context is refused before anything is changed.

    Args:
        request: Current request; the peer and reading parameters come from its form.
        session: Active database session.
        viewer: The authenticated user.
        back_context: The ``back_context`` the form carried.
        submission_id: The submission the request would change.

    Returns:
        The validated context, or ``None`` when the form does not use it.

    Raises:
        HTTPException: 404 when the context fails validation.
    """
    if back_context != SIMILARITY_PAIR_BACK_CONTEXT:
        return None
    row = (
        await session.execute(
            select(
                arena_submissions.c.user_id,
                arena_submissions.c.problem_id,
                arena_submissions.c.problem_set_id,
                arena_problem_sets.c.class_id,
            )
            .select_from(
                arena_submissions.outerjoin(
                    arena_problem_sets, arena_submissions.c.problem_set_id == arena_problem_sets.c.id
                )
            )
            .where(arena_submissions.c.id == submission_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=EVIDENCE_GONE)
    return await authorize_similarity_context(
        request,
        session,
        viewer=viewer,
        back_context=back_context,
        class_id=row.class_id,
        set_id=row.problem_set_id,
        problem_id=row.problem_id,
        submission_id=submission_id,
        owner_id=row.user_id,
    )
