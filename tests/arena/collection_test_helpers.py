#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Focused application harness retaining production authentication and response protections."""

import io

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import Response
from fastapi.routing import APIRoute
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.routing import Mount

from arena.dependencies.access_control import enforce_arena_authentication
from arena.error_handlers import arena_http_exception_handler
from arena.image_upload_limits import ARENA_LOGO_MAX_FILE_SIZE, arena_image_upload_rules
from shared.services.imageprocessing_service import ImageProcessingService
from shared.services.multipart_file_size import MultipartFileSizeLimitMiddleware
from shared.services.security_headers import SecurityHeaderSettings, SecurityHeadersMiddleware
from tests.arena.test_arena_problem_detail_routes import _build_problem_detail_app


def collection_app(session: AsyncSession) -> FastAPI:
    """Clone the established test harness with the real global authentication gate."""
    source = _build_problem_detail_app(session)
    app = FastAPI(dependencies=[Depends(enforce_arena_authentication)])
    app.state = source.state
    app.user_middleware = source.user_middleware.copy()
    app.exception_handlers = source.exception_handlers.copy()
    app.add_exception_handler(HTTPException, arena_http_exception_handler)
    app.include_router(source.router)
    app.router.routes.extend(route for route in source.router.routes if isinstance(route, Mount))

    async def admin_sidebar_stub() -> Response:
        """Render navigation-only targets absent from the focused harness."""
        return Response("admin")

    for name in (
        "arena_admin_dashboard_service_status",
        "arena_admin_dashboard_security_events",
        "arena_admin_dashboard_login_history",
        "arena_admin_dashboard_submissions",
        "arena_admin_dashboard_ai_usage",
        "arena_admin_affiliation_list",
        "arena_admin_user_list",
        "arena_admin_dashboard_terms",
        "arena_admin_dashboard_email_templates",
        "arena_admin_dashboard_problem_templates",
        "arena_admin_category_list",
    ):
        if not any(getattr(route, "name", None) == name for route in app.routes):
            app.add_api_route("/test-admin/" + name, admin_sidebar_stub, name=name)
    app.state.image_service = ImageProcessingService()
    app.add_middleware(MultipartFileSizeLimitMiddleware, rules=arena_image_upload_rules(ARENA_LOGO_MAX_FILE_SIZE))
    app.add_middleware(
        SecurityHeadersMiddleware,
        settings=SecurityHeaderSettings(enabled=True, csp_report_only=False, hsts_enabled=False),
    )
    assert any(isinstance(route, APIRoute) and route.name == "arena_collection_problem_list" for route in app.routes)
    return app


def logo_bytes(size: tuple[int, int] = (160, 80), color: str = "green") -> bytes:
    """Return a deterministic image for actual validation/cropping tests."""
    data = io.BytesIO()
    Image.new("RGB", size, color).save(data, format="PNG")
    return data.getvalue()
