#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for shared security headers."""

from __future__ import annotations

import pytest
from starlette.datastructures import MutableHeaders
from starlette.responses import Response

from shared.services.security_headers import SecurityHeaderSettings, allow_external_images, apply_security_headers


def test_security_headers_include_csp_report_only_and_browser_baseline() -> None:
    headers = MutableHeaders()

    apply_security_headers(
        headers,
        settings=SecurityHeaderSettings(enabled=True, csp_report_only=True, hsts_enabled=False),
    )

    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "SAMEORIGIN"
    assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "camera=()" in headers["Permissions-Policy"]
    # The Arena security profile asks for browser geolocation, so same-origin must stay allowed.
    assert "geolocation=(self)" in headers["Permissions-Policy"]
    assert headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "Content-Security-Policy-Report-Only" in headers
    assert "Content-Security-Policy" not in headers
    assert "Strict-Transport-Security" not in headers
    # Cloudflare injects its RUM beacon at the edge; allow it so enforcing CSP
    # does not block Cloudflare's own script.
    csp = headers["Content-Security-Policy-Report-Only"]
    assert "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' https://static.cloudflareinsights.com" in csp
    assert "connect-src 'self' https://cloudflareinsights.com" in csp


def test_security_headers_include_hsts_when_enabled() -> None:
    headers = MutableHeaders()

    apply_security_headers(
        headers,
        settings=SecurityHeaderSettings(enabled=True, csp_report_only=False, hsts_enabled=True),
    )

    assert headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"
    assert "Content-Security-Policy" in headers


@pytest.mark.parametrize("report_only", [False, True])
def test_external_images_marker_widens_only_img_src_and_is_not_exposed(report_only: bool) -> None:
    headers = allow_external_images(Response()).headers
    baseline = MutableHeaders()
    settings = SecurityHeaderSettings(enabled=True, csp_report_only=report_only, hsts_enabled=False)
    apply_security_headers(headers, settings=settings)
    apply_security_headers(baseline, settings=settings)

    csp = "Content-Security-Policy-Report-Only" if report_only else "Content-Security-Policy"
    assert "X-NOCA-External-Images" not in headers
    assert "img-src 'self' data: blob: http: https:" in headers[csp]
    assert (
        headers[csp].replace("img-src 'self' data: blob: http: https:", "img-src 'self' data: blob:") == baseline[csp]
    )


def test_default_csp_does_not_allow_external_images() -> None:
    headers = MutableHeaders()
    apply_security_headers(
        headers,
        settings=SecurityHeaderSettings(enabled=True, csp_report_only=False, hsts_enabled=False),
    )

    assert "img-src 'self' data: blob:;" in headers["Content-Security-Policy"]
