#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""UberAdmin read-only visibility for effective problem authoring templates."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from web.dependencies import get_uberadmin
from web.models.users import UberAdmin
from web.services.problem_templates import web_problem_templates

router = APIRouter(prefix="/uberadmin", tags=["uberadmin"])


def _templates(request: Request) -> Jinja2Templates:
    """Return the application's configured Jinja environment."""
    return request.app.state.templates  # type: ignore[no-any-return]


@router.get("/problem-templates", response_class=HTMLResponse, name="uberadmin_problem_templates")
async def problem_templates(
    request: Request,
    uberadmin: UberAdmin = Depends(get_uberadmin),
) -> HTMLResponse:
    """Show the effective guidelines and starters, and this process's override state."""
    return _templates(request).TemplateResponse(
        request,
        "uberadmin/problem_templates.html",
        {"current_user": uberadmin, "problem_templates": web_problem_templates().describe()},
    )
