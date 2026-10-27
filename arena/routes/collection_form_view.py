#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared collection form rendering, including non-destructive validation errors."""

from typing import cast

from fastapi import Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection
from arena.models.arena_users import ArenaUser
from arena.services.admin_collection_service import DESCRIPTION_LENGTH_ERROR, get_problem_count
from shared.services.security_headers import allow_external_images


async def collection_form_response(
    request: Request,
    session: AsyncSession,
    admin: ArenaUser,
    *,
    collection: ArenaCollection | None = None,
    form: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    back_url: str,
    page: str = "1",
    per_page: str = "25",
    search: str = "",
) -> HTMLResponse:
    """Render saved or submitted fields without fetching deferred logo payloads."""
    if form is None:
        form = (
            {
                "name": collection.name,
                "slug": collection.slug,
                "url": collection.url or "",
                "description": collection.description,
            }
            if collection
            else {"name": "", "slug": "", "url": "", "description": ""}
        )
    response = request.app.state.arena_templates.TemplateResponse(
        request,
        "admin/collection_form.html",
        {
            "mode": "edit" if collection else "create",
            "collection": collection,
            "form": form,
            "errors": errors or {},
            "description_error_revalidatable": bool(errors and errors.get("description") == DESCRIPTION_LENGTH_ERROR),
            "back_url": back_url,
            "page": page,
            "per_page": per_page,
            "search": search,
            "problem_count": await get_problem_count(session, collection.id) if collection else 0,
            "current_user": admin,
        },
        status_code=422 if errors else 200,
    )
    return cast(HTMLResponse, allow_external_images(response))
