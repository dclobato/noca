#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Safe outbound HTTP request service."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import requests
from requests.exceptions import ConnectionError, HTTPError, RequestException, Timeout

from .errors import NetworkServiceError
from .validation import (
    build_safe_request_kwargs,
    get_ip_from_request,
    get_source_port_from_request,
    get_trusted_source_port_from_request,
    is_private_network,
    sanitize_headers,
    sanitize_params,
    validate_and_parse_url,
    validate_not_private_network,
)


class NetworkService:
    """Service for making safe HTTP requests with validation and SSRF protection."""

    DEFAULT_TIMEOUT = 10
    MAX_RESPONSE_SIZE = 10 * 1024 * 1024

    def __init__(self, logger: logging.Logger | None = None) -> None:
        """Initialize the NetworkService."""
        self._logger = logger or logging.getLogger(__name__)

    _validate_not_private_network = staticmethod(validate_not_private_network)
    get_ip_from_request = staticmethod(get_ip_from_request)
    get_source_port_from_request = staticmethod(get_source_port_from_request)
    get_trusted_source_port_from_request = staticmethod(get_trusted_source_port_from_request)
    validate_and_parse_url = staticmethod(validate_and_parse_url)
    sanitize_params = staticmethod(sanitize_params)
    is_private_network = staticmethod(is_private_network)
    sanitize_headers = staticmethod(sanitize_headers)
    build_safe_request_kwargs = staticmethod(build_safe_request_kwargs)

    def make_json_request(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        header: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Perform a safe HTTP GET request that returns JSON."""
        content = self._request_content(
            url,
            params,
            header,
            accept="application/json",
            timeout=self.DEFAULT_TIMEOUT,
            max_response_size=self.MAX_RESPONSE_SIZE,
        )
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            text = self._decode_with_fallback(content)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            snippet = text[:200] + ("..." if len(text) > 200 else "")
            raise NetworkServiceError(f"Error while processing JSON: {exc}. Start of response: {snippet}") from exc
        if not isinstance(data, dict):
            raise NetworkServiceError(f"JSON response is not an object/dict. Actual type: {type(data).__name__}")
        return data

    def make_text_request(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        header: dict[str, Any] | None = None,
        *,
        timeout: int = DEFAULT_TIMEOUT,
        max_response_size: int = MAX_RESPONSE_SIZE,
    ) -> str:
        """Download complete UTF-8 text through the shared validated HTTP path.

        Args:
            url: URL to fetch; redirects are refused for text downloads.
            params: Optional query parameters.
            header: Optional request headers.
            timeout: Positive network timeout and streaming deadline in seconds.
            max_response_size: Positive maximum decoded response size in bytes.

        Returns:
            The response decoded strictly as UTF-8.

        Raises:
            NetworkServiceError: If HTTP, decoding, size, or deadline checks fail.
            ValueError: If request parameters or download bounds are invalid.
        """
        if timeout <= 0 or max_response_size <= 0:
            raise ValueError("Download timeout and response size must be positive")
        content = self._request_content(
            url,
            params,
            header,
            accept="text/plain",
            timeout=timeout,
            max_response_size=max_response_size,
            complete_text=True,
        )
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise NetworkServiceError("Text response is not valid UTF-8") from exc

    def _request_content(
        self,
        url: str,
        params: dict[str, Any] | None,
        header: dict[str, Any] | None,
        *,
        accept: str,
        timeout: int,
        max_response_size: int,
        complete_text: bool = False,
    ) -> bytes:
        """Stream bounded content with common URL validation and HTTP errors."""
        default_headers = {"Accept": accept, "Accept-Encoding": "gzip, deflate"}
        validated_url, kwargs, max_redirects = build_safe_request_kwargs(
            url=url,
            params=params,
            headers=header,
            timeout=timeout,
            default_headers=default_headers,
        )
        if complete_text:
            kwargs["allow_redirects"] = False
        deadline = time.monotonic() + timeout if complete_text else None
        try:
            with requests.Session() as session:
                session.max_redirects = max_redirects
                with session.get(validated_url, **kwargs) as response:
                    try:
                        response.raise_for_status()
                    except HTTPError as exc:
                        # Read any provider error details while the response is open.
                        raise self._map_http_error(validated_url, exc) from exc
                    if complete_text and response.status_code != 200:
                        raise NetworkServiceError(f"Text download returned HTTP {response.status_code}")
                    content_length = response.headers.get("Content-Length")
                    if content_length and int(content_length) > max_response_size:
                        raise NetworkServiceError(f"Response exceeded max size of {max_response_size} bytes")
                    content = bytearray()
                    for chunk in response.iter_content(chunk_size=8192):
                        if deadline is not None and time.monotonic() >= deadline:
                            raise NetworkServiceError("Text download exceeded its total deadline")
                        content.extend(chunk)
                        if len(content) > max_response_size:
                            raise NetworkServiceError(f"Response exceeded max size of {max_response_size} bytes")
                    if deadline is not None and time.monotonic() >= deadline:
                        raise NetworkServiceError("Text download exceeded its total deadline")
                    return bytes(content)
        except Timeout as exc:
            raise NetworkServiceError(f"Timeout: request to {validated_url} exceeded {timeout} seconds") from exc
        except ConnectionError as exc:
            raise NetworkServiceError(
                f"Connection error to {validated_url}: check network connectivity and whether the server is reachable"
            ) from exc
        except HTTPError as exc:
            raise self._map_http_error(validated_url, exc) from exc
        except RequestException as exc:
            raise NetworkServiceError(f"Error while requesting {validated_url}: {exc}") from exc
        except ValueError, NetworkServiceError:
            raise
        except Exception as exc:
            raise NetworkServiceError(
                f"Unexpected error while requesting {validated_url}: {type(exc).__name__}: {exc}"
            ) from exc

    def _decode_with_fallback(self, content: bytes) -> str:
        """Decode response bytes with common encoding fallbacks."""
        for encoding in ["latin-1", "iso-8859-1", "cp1252"]:
            try:
                return content.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise NetworkServiceError("Could not decode response body")

    def _map_http_error(self, validated_url: str, exc: HTTPError) -> NetworkServiceError:
        """Translate HTTP errors to service errors with user-facing detail."""
        response = exc.response
        if response is None:
            return NetworkServiceError(f"HTTP error while requesting {validated_url}: {exc}")

        status_code = response.status_code
        if 500 <= status_code < 600:
            return NetworkServiceError(
                f"Server error {status_code} while requesting {validated_url}: {response.reason}"
            )
        if 400 <= status_code < 500:
            error_detail = ""
            try:
                error_body = response.json()
                error_detail = f" - {error_body.get('error', error_body.get('message', ''))}"
            except Exception:
                pass
            return NetworkServiceError(f"HTTP error {status_code}: {response.reason}{error_detail}")
        return NetworkServiceError(f"Unexpected HTTP error {status_code}: {response.reason}")
