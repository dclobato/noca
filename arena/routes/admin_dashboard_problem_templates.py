#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena admin read-only visibility for effective problem authoring templates."""

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response

from arena.dependencies.admin import require_arena_admin
from arena.models.arena_users import ArenaUser
from arena.services.problem_templates import arena_problem_templates

router = APIRouter(prefix="/admin/dashboard", tags=["arena-admin"])


def _html(response: Any) -> HTMLResponse:
    """Cast a template response for type-checker satisfaction."""
    return cast(HTMLResponse, response)


@router.get("/problem-templates", response_class=HTMLResponse, name="arena_admin_dashboard_problem_templates")
async def admin_dashboard_problem_templates(
    request: Request,
    admin: ArenaUser = Depends(require_arena_admin),
) -> Response:
    """Show the effective guidelines and starters, and this process's override state."""
    return _html(
        request.app.state.arena_templates.TemplateResponse(
            request,
            "admin/dashboard_problem_templates.html",
            {"current_user": admin, "problem_templates": arena_problem_templates().describe()},
        )
    )
