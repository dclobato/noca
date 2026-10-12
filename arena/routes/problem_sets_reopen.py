#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena administrator route that reopens a closed problem set."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.admin import require_arena_admin
from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_users import ArenaUser
from arena.routes.class_route_guards import problem_set_manage_url, read_nav_context
from arena.services.arena_problem_set_reopen_service import reopen_problem_set
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
    ArenaProblemSetValidationError,
)
from arena.services.user_timezone_service import parse_user_datetime_local
from shared.services.admin_audit import record_admin_action

router = APIRouter(tags=["arena-classes"])

_MAX_REASON_LENGTH = 500


@router.post(
    "/classes/{class_id}/problem-sets/{set_id}/reopen",
    name="arena_class_problem_set_reopen",
)
async def class_problem_set_reopen(
    request: Request,
    class_id: str,
    set_id: str,
    flash: FlashDep,
    deadline: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
    current_user: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Reopen a closed problem set, discarding its frozen snapshots (admin only)."""
    problem_set = await session.get(ArenaProblemSet, set_id)
    if problem_set is None or problem_set.class_id != class_id:
        raise HTTPException(status_code=404, detail="Problem set not found")
    manage_url = problem_set_manage_url(
        request, class_id=class_id, set_id=set_id, context=await read_nav_context(request)
    )
    reason_text = reason.strip()
    try:
        if not reason_text or len(reason_text) > _MAX_REASON_LENGTH:
            raise ArenaProblemSetValidationError(f"Give a reason of up to {_MAX_REASON_LENGTH} characters.")
        try:
            new_deadline = parse_user_datetime_local(deadline, current_user) if deadline.strip() else None
        except ValueError as exc:
            raise ArenaProblemSetValidationError(str(exc)) from exc
        if new_deadline is None:
            raise ArenaProblemSetValidationError("A new deadline is required.")
        result = await reopen_problem_set(
            session,
            actor_id=current_user.id,
            actor_role=current_user.role,
            set_id=set_id,
            new_deadline=new_deadline,
            now=datetime.now(UTC),
        )
        await record_admin_action(
            session,
            request,
            module="arena",
            actor_user_id=current_user.id,
            actor_label=current_user.email_normalizado,
            action="reopen",
            target_type="arena_problem_set",
            target_id=set_id,
            detail=(
                f"reason={reason_text};previous_deadline={result.previous_deadline};"
                f"new_deadline={result.new_deadline};previous_frozen_at={result.previous_frozen_at};"
                + ";".join(f"discarded_{name}={count}" for name, count in result.discarded.items())
            ),
        )
        await session.commit()
        flash(
            "Problem set reopened. Its snapshots will be rebuilt when the new deadline passes.", FlashCategory.SUCCESS
        )
    except ArenaProblemSetValidationError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.WARNING)
    except (ArenaProblemSetNotFoundError, ArenaProblemSetPermissionError) as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    return RedirectResponse(url=manage_url, status_code=303)
