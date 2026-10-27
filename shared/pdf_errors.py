#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Opt-in browser error pages for renderer-backed PDF downloads."""

from collections.abc import Mapping
from typing import cast

from fastapi import HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import Response

from shared.error_handlers import (
    BackendErrorConfig,
    ExceptionHandler,
    is_ajax_request,
    render_error_response,
    request_accepts_html,
)


class PdfUnavailableError(HTTPException):
    """Signal a PDF failure with a safe, user-facing message and retry headers."""

    def __init__(self, detail: str, *, headers: Mapping[str, str] | None = None) -> None:
        """Create a retryable PDF response without exposing renderer internals.

        Args:
            detail: Public message describing the unavailable PDF.
            headers: Existing response headers, including any Retry-After value.
        """
        super().__init__(status_code=503, detail=detail, headers=dict(headers) if headers else None)


def create_pdf_exception_handler(config: BackendErrorConfig) -> ExceptionHandler:
    """Create a PDF handler that reuses application-owned error presentation.

    Args:
        config: The application's existing backend-error template configuration.

    Returns:
        A handler rendering HTML for browser navigation and JSON for API/AJAX clients.
    """

    async def pdf_exception_handler(request: Request, exc: Exception) -> Response:
        """Preserve PDF error details and headers in the client's response format."""
        pdf_error = cast(PdfUnavailableError, exc)
        if is_ajax_request(request) or not request_accepts_html(request):
            return await http_exception_handler(request, pdf_error)
        return render_error_response(
            request,
            config,
            status_code=503,
            heading="PDF temporarily unavailable",
            message=pdf_error.detail,
            detail=pdf_error.detail,
            headers=pdf_error.headers,
        )

    return pdf_exception_handler
