#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real Help router with a dashboard that renders the production flash banner."""

from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from arena.dependencies.auth import get_current_arena_user
from arena.models.arena_users import ArenaUser
from tests.arena.test_arena_teacher_feedback import _build_app


def build_help_app(session: AsyncSession) -> FastAPI:
    """Build the existing Help test app with a real base-template dashboard.

    Args:
        session: Test database session.

    Returns:
        App whose dashboard consumes and renders flash messages as production does.
    """
    app = _build_app(session)
    app.state.arena_templates.env.filters["fmt_shell_cmd"] = lambda cmd: "" if not cmd else " ".join(cmd)
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, "name", "") != "arena_dashboard"]

    @app.get("/dashboard", name="arena_dashboard", response_class=HTMLResponse)
    async def dashboard(
        request: Request, current_user: Annotated[ArenaUser | None, Depends(get_current_arena_user)]
    ) -> HTMLResponse:
        """Render the real shell, including the flash-message macro."""
        return app.state.arena_templates.TemplateResponse(request, "_base.html", {"current_user": current_user})

    return app
