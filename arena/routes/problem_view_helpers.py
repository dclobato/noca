#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared access, HTML casting, and relative-time helpers for problem views."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import (
    problem_browse_service,
)
from arena.services.problem_access_service import can_view_problem, current_actor_privileges
from shared.services.locked_testcase_reads import Recheck, TestCaseNotPublic


def recheck_arena_problem_access(
    session: AsyncSession,
    problem: ArenaProblem,
    current_user: ArenaUser,
) -> Recheck:
    """Re-verify Arena visibility and viewer standing from fresh rows under the lock.

    An editor action can replace sample files and disable the problem in the
    same transaction. Re-checking access once the lock is held ensures a waiting
    request does not serve newly committed files after its visibility was revoked.
    """
    user_id = current_user.id

    async def _recheck() -> None:
        privileges = await current_actor_privileges(session, user_id)
        if privileges is None:
            raise TestCaseNotPublic(problem.id)
        await session.refresh(problem, attribute_names=["enabled", "retired_at", "owner_id"])
        if not await can_view_problem(
            session,
            problem,
            viewer_id=user_id,
            viewer_role=privileges.role,
            viewer_can_edit=privileges.can_edit,
        ):
            raise TestCaseNotPublic(problem.id)

    return _recheck


async def _accessible_problem(
    session: AsyncSession,
    arena_number: int,
    current_user: ArenaUser,
) -> tuple[ArenaProblem, problem_browse_service.AuthorInfo] | None:
    """Load a public problem or an assignment/history-visible problem."""
    return await problem_browse_service.get_enabled_problem_by_number(
        session,
        arena_number,
        viewer_id=current_user.id,
        viewer_role=current_user.role,
        viewer_can_edit=current_user.can_edit,
    )


def _html(response: Any) -> HTMLResponse:
    """Cast a TemplateResponse to HTMLResponse for type-checker satisfaction."""
    return cast(HTMLResponse, response)


def _relative_time(dt: datetime) -> str:
    """Return a human-readable relative time string for *dt* vs. now (UTC).

    Args:
        dt: An aware or naïve datetime to compare against UTC now.

    Returns:
        str: A phrase like "3 days ago" or "just now".
    """
    now = datetime.now(UTC)
    aware_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
    delta = now - aware_dt
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        m = seconds // 60
        return f"{m} minute{'s' if m != 1 else ''} ago"
    if seconds < 86400:
        h = seconds // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    if seconds < 7 * 86400:
        d = seconds // 86400
        return f"{d} day{'s' if d != 1 else ''} ago"
    if seconds < 30 * 86400:
        w = seconds // (7 * 86400)
        return f"{w} week{'s' if w != 1 else ''} ago"
    if seconds < 365 * 86400:
        mo = seconds // (30 * 86400)
        return f"{mo} month{'s' if mo != 1 else ''} ago"
    y = seconds // (365 * 86400)
    return f"{y} year{'s' if y != 1 else ''} ago"
