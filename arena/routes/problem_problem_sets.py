#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Problem-detail route for assigning a problem to a teacher's problem set."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.routes.problem_list_back_state import problem_detail_url
from arena.services import admin_collection_service, arena_problem_assignment_service
from arena.services.arena_problem_assignment_service import (
    ProblemAssignmentPermissionError,
    ProblemAssignmentProblemNotFoundError,
    ProblemAssignmentSelectionError,
)
from arena.services.pagination_service import parse_page
from arena.services.problem_catalogue_query import safe_sort
from arena.services.problem_source_filter import normalize_source_filter
from arena.services.statement_language_service import safe_statement_language
from shared.http_params import DbId
from shared.services.problem_definition_view import safe_validator_type

router = APIRouter(tags=["arena-problems"])


@router.post(
    "/problems/{arena_number:dbid}/problem-sets",
    name="arena_problem_problem_set_add",
)
async def arena_problem_problem_set_add(
    request: Request,
    arena_number: DbId,
    flash: FlashDep,
    problem_set_id: Annotated[str, Form()],
    back_page: Annotated[str, Form()] = "1",
    back_search: Annotated[str, Form()] = "",
    back_sort_by: Annotated[str, Form()] = "",
    back_category_slugs: Annotated[list[str] | None, Form()] = None,
    back_collection_slug: Annotated[str, Form()] = "",
    back_judge_type: Annotated[str, Form()] = "",
    back_language: Annotated[str, Form()] = "",
    back_source: Annotated[str, Form()] = "",
    back_collection_path: Annotated[bool, Form()] = False,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Add the current problem to an eligible teacher-owned problem set."""
    now = datetime.now(UTC)
    try:
        await arena_problem_assignment_service.add_problem_to_problem_set(
            session,
            actor_id=current_user.id,
            actor_role=current_user.role,
            arena_number=arena_number,
            problem_set_id=problem_set_id,
            today=now.date(),
            now=now,
        )
        await session.commit()
        flash("Problem added to the problem set.", FlashCategory.SUCCESS)
    except ProblemAssignmentPermissionError as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except ProblemAssignmentProblemNotFoundError as exc:
        await session.rollback()
        raise HTTPException(status_code=404, detail="Problem not found") from exc
    except ProblemAssignmentSelectionError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.WARNING)
    if back_collection_slug or back_collection_path:
        collection = await admin_collection_service.get_collection_by_slug(session, back_collection_slug)
        if collection is None:
            back_collection_path = False
            back_collection_slug = ""
            back_page = "1"
        else:
            back_collection_slug = collection.slug
            if back_collection_path:
                membership = await session.scalar(
                    select(ArenaProblem.collection_id).where(ArenaProblem.arena_number == arena_number)
                )
                if membership != collection.id:
                    back_collection_path = False
    validator_type = safe_validator_type(back_judge_type)
    language = safe_statement_language(back_language)
    redirect_url = problem_detail_url(
        request,
        arena_number=arena_number,
        back_page=str(parse_page(back_page)),
        back_search=back_search,
        back_sort_by=safe_sort(back_sort_by, back_search),
        back_category_slugs=back_category_slugs or [],
        back_collection_slug=back_collection_slug,
        back_judge_type=validator_type.value if validator_type else "",
        back_language=language.value if language else "",
        back_source=normalize_source_filter(back_source),
        collection_path=back_collection_path,
    )
    return RedirectResponse(url=redirect_url, status_code=303)
