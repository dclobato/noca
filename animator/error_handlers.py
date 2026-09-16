#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Neutral animator HTTP and backend exception responses.

The animator's refusals are load-bearing: ``animator/dependencies.py`` requires
that an unknown slug, a contest with ``animator_enabled=false``, and the control
kill switch are indistinguishable from one another.  The shared handlers derive
their response from the status code alone and never from the cause, so that
guarantee holds for the neutral body exactly as it did for the framework
default.

The control API's own refusals carry authored ``detail`` strings that
``animator/static/js/control.js`` reads back, and those pass through untouched.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from animator.models.client_version import (
    CLIENT_VERSION_ERROR_CODE,
    CLIENT_VERSION_STATUS,
    ClientVersionUnsupportedError,
    major_of,
)
from shared.error_handlers import (
    BackendErrorConfig,
    create_backend_error_handlers,
    register_backend_error_handlers,
    register_generic_error_handlers,
)

logger = logging.getLogger(__name__)

_backend_config = BackendErrorConfig(
    logger=logger,
    templates_state_attr="templates",
    template_name="errors/backend.html",
    unavailable_heading="The animator is temporarily unavailable",
)
_backend_handlers = create_backend_error_handlers(_backend_config)
database_exception_handler = _backend_handlers.database
unexpected_exception_handler = _backend_handlers.unexpected


async def client_version_exception_handler(request: Request, exc: Exception) -> Response:
    """Answer an unsupported control client with a machine-readable refusal.

    The generic handlers can only produce ``{"detail": ...}``, and ``detail``
    has to stay a plain string: it is what the browser panel and the Android
    remote already render, and an object there would show them nothing. The
    machine-readable ``code`` and the two versions are therefore additive keys
    beside it, so a client can tell "install the current app" apart from "you
    lost the lease" without reading prose.

    Starlette resolves handlers along the exception's MRO, so this one wins over
    the generic ``HTTPException`` handler, while ``ControlAuditRoute`` -- which
    sees the exception first -- still audits the refusal once by its status.

    Args:
        request: The refused request; unused, and never echoed.
        exc: The refusal, always a :class:`ClientVersionUnsupportedError`.

    Returns:
        The ``426`` response, with no ``Upgrade`` or ``Retry-After`` header:
        there is no protocol to name, and retrying cannot help.
    """
    assert isinstance(exc, ClientVersionUnsupportedError)
    return JSONResponse(
        {
            "detail": exc.detail,
            "code": CLIENT_VERSION_ERROR_CODE,
            "server_version": exc.server_version,
            "required_major": major_of(exc.server_version),
            "client_version": exc.client_version,
        },
        status_code=CLIENT_VERSION_STATUS,
    )


def register_error_handlers(app: FastAPI) -> None:
    """Register all animator HTTP and backend exception handlers."""
    register_backend_error_handlers(app, _backend_handlers)
    register_generic_error_handlers(app, _backend_config)
    app.add_exception_handler(ClientVersionUnsupportedError, client_version_exception_handler)
