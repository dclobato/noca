#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena teacher route that sets the languages a problem set accepts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user
from arena.models.arena_users import ArenaUser
from arena.routes.class_route_guards import problem_set_manage_url, read_nav_context, require_problem_set_manager
from arena.services.arena_problem_set_language_service import update_language_policy
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
    ArenaProblemSetValidationError,
)

router = APIRouter(tags=["arena-classes"])


@router.post(
    "/classes/{class_id}/problem-sets/{set_id}/languages",
    name="arena_class_problem_set_update_languages",
)
async def class_problem_set_update_languages(
    request: Request,
    class_id: str,
    set_id: str,
    flash: FlashDep,
    language_mode: Annotated[str, Form()] = "",
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Save whether the set accepts every language or only a selection.

    Args:
        request: Current HTTP request; its form carries repeated ``language_ids``.
        class_id: Class that owns the set.
        set_id: Problem set UUID.
        flash: Flash message dependency.
        language_mode: ``ALL`` or ``SELECTED``.
        current_user: Authenticated Arena user, or None for guests.
        session: Active database session.

    Returns:
        Response: 303 redirect back to the manage page.

    Raises:
        HTTPException: 404 when the set is not in the class, 403 when not allowed.
    """
    user_or_redirect, _class_detail = await require_problem_set_manager(
        request, current_user, class_id=class_id, session=session
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    form = await request.form()
    try:
        await update_language_policy(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            class_id=class_id,
            set_id=set_id,
            mode=language_mode,
            language_ids=[str(value) for value in form.getlist("language_ids")],
            now=datetime.now(UTC),
        )
        await session.commit()
        flash("Language settings updated.", FlashCategory.SUCCESS)
    except ArenaProblemSetNotFoundError as exc:
        await session.rollback()
        raise HTTPException(status_code=404, detail="Problem set not found") from exc
    except ArenaProblemSetPermissionError as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except ArenaProblemSetValidationError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.WARNING)
    url = problem_set_manage_url(request, class_id=class_id, set_id=set_id, context=await read_nav_context(request))
    return RedirectResponse(url=url, status_code=303)
