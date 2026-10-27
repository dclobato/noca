#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Production error registration and templates for PDF response tests."""

from importlib import import_module
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from fastapi_flash import setup_flash
from starlette.routing import Mount


def build_pdf_error_app(module: str) -> FastAPI:
    """Build a fresh application with production error presentation and assets.

    Args:
        module: Web or Arena module name.

    Returns:
        An app without startup workers or authentication middleware, so each test
        can override the real route dependencies without external infrastructure.
    """
    root = Path(__file__).resolve().parents[1]
    main = import_module(f"{module}.main")
    app = FastAPI()
    app.router.routes.extend(route for route in main.app.routes if isinstance(route, Mount))

    @app.get("/", name="contests_list" if module == "web" else "arena_dashboard")
    async def home() -> Response:
        """Supply the error page's navigation destination without its backend."""
        return Response("home")

    import_module(f"{module}.error_handlers").register_error_handlers(app)
    templates = Jinja2Templates(directory=[root / module / "template", root / "shared/template"])
    if module == "arena":
        from arena.template_globals import register_arena_template_globals

        register_arena_template_globals(templates, app_version="test")
        app.state.arena_templates = templates
    else:
        from web.template_globals import register_template_globals

        register_template_globals(templates)
        setup_flash(templates)
        templates.env.globals.update(brand_name="NOCA Contest", app_version="test")
        app.state.templates = templates
    return app
