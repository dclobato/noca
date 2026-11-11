#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared HTTP security-header middleware for NOCA ASGI apps."""

from __future__ import annotations

from dataclasses import dataclass

from starlette.datastructures import MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Internal response header a route sets (via :func:`allow_external_images`) to
#: widen ``img-src`` for that one document. The middleware consumes it, so it
#: never reaches the client.
EXTERNAL_IMAGES_MARKER = "X-NOCA-External-Images"


def allow_external_images[ResponseT: Response](response: ResponseT) -> ResponseT:
    """Let one HTML response load images from any HTTP(S) host.

    Used only by documents that render editorial Markdown, where authors may
    embed external images. Every other directive keeps its normal value.

    Args:
        response: Response to mark.

    Returns:
        The same response, for chaining.
    """
    response.headers[EXTERNAL_IMAGES_MARKER] = "1"
    return response


@dataclass(frozen=True, slots=True)
class SecurityHeaderSettings:
    """Security-header settings used by the ASGI middleware."""

    enabled: bool
    csp_report_only: bool
    hsts_enabled: bool


class SecurityHeadersMiddleware:
    """Set conservative browser security headers on every HTTP response."""

    def __init__(self, app: ASGIApp, *, settings: SecurityHeaderSettings) -> None:
        """Initialize the middleware.

        Args:
            app: Wrapped ASGI application.
            settings: Runtime header settings.
        """
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI request."""
        if scope["type"] != "http" or not self.settings.enabled:
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                apply_security_headers(headers, settings=self.settings)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def apply_security_headers(headers: MutableHeaders, *, settings: SecurityHeaderSettings) -> None:
    """Apply shared security headers to a mutable response-header mapping."""
    external_images = headers.get(EXTERNAL_IMAGES_MARKER) is not None
    if external_images:
        del headers[EXTERNAL_IMAGES_MARKER]
    _setdefault_header(headers, "X-Content-Type-Options", "nosniff")
    _setdefault_header(headers, "Referrer-Policy", "strict-origin-when-cross-origin")
    _setdefault_header(headers, "X-Frame-Options", "SAMEORIGIN")
    _setdefault_header(
        headers,
        "Permissions-Policy",
        "accelerometer=(), camera=(), geolocation=(self), gyroscope=(), microphone=(), payment=(), usb=()",
    )
    _setdefault_header(headers, "Cross-Origin-Opener-Policy", "same-origin")
    _setdefault_header(headers, "Cross-Origin-Resource-Policy", "same-origin")
    if settings.hsts_enabled:
        _setdefault_header(headers, "Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    csp_header = "Content-Security-Policy-Report-Only" if settings.csp_report_only else "Content-Security-Policy"
    _setdefault_header(headers, csp_header, _build_csp(external_images=external_images))


def _setdefault_header(headers: MutableHeaders, name: str, value: str) -> None:
    """Set a header only when an upstream layer has not already set it."""
    if name not in headers:
        headers[name] = value


def _build_csp(*, external_images: bool = False) -> str:
    """Return a CSP compatible with current self-hosted and inline template assets.

    Args:
        external_images: Also allow ``http:`` and ``https:`` images.
    """
    img_src = "img-src 'self' data: blob:" + (" http: https:" if external_images else "")
    return "; ".join(
        [
            "default-src 'self'",
            "base-uri 'self'",
            "object-src 'self'",
            "frame-ancestors 'self'",
            img_src,
            "font-src 'self' data:",
            "style-src 'self' 'unsafe-inline'",
            # Cloudflare injects its Web Analytics/RUM beacon at the edge: the script
            # is served from static.cloudflareinsights.com and reports back to the
            # apex cloudflareinsights.com. Per Cloudflare's CSP guidance, script-src
            # allows the static host and connect-src allows the apex.
            # 'wasm-unsafe-eval' lets the Graphviz worker compile Viz.js's WebAssembly. It allows
            # WebAssembly compilation only, not eval() or new Function().
            "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' https://static.cloudflareinsights.com",
            "connect-src 'self' https://cloudflareinsights.com",
            "form-action 'self'",
        ]
    )
