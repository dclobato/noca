#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared TXT/JSON downloads reuse validated, bounded HTTP streaming."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from requests.exceptions import ConnectionError, HTTPError, Timeout

from shared.services.network_utils import NetworkService, NetworkServiceError
from shared.services.network_utils import service as network

_URL = "https://example.com/domains.txt"


@pytest.fixture
def response(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Provide context-managed HTTP objects without any real network calls."""
    result = MagicMock()
    result.status_code = 200
    result.headers = {}
    result.iter_content.return_value = [b"mailinator.com\n", "bücher.de".encode()]
    result.__enter__.return_value = result
    session = MagicMock()
    session.get.return_value = result
    session.__enter__.return_value = session
    monkeypatch.setattr(network.requests, "Session", lambda: session)
    result.session = session
    return result


def test_txt_download_uses_shared_validation_and_closes_resources(response: MagicMock) -> None:
    """Text mode requests UTF-8 data with streaming and refuses redirects."""
    service = NetworkService()
    assert service.make_text_request(_URL, timeout=30) == "mailinator.com\nbücher.de"
    response.session.get.assert_called_once_with(
        _URL,
        timeout=30,
        allow_redirects=False,
        stream=True,
        headers={"Accept": "text/plain", "Accept-Encoding": "gzip, deflate"},
    )
    response.__exit__.assert_called_once()
    response.session.__exit__.assert_called_once()


def test_request_validation_runs_before_http(response: MagicMock) -> None:
    """Invalid URL schemes cannot reach the request client."""
    with pytest.raises((ValueError, NetworkServiceError)):
        NetworkService().make_text_request("file:///etc/passwd")
    response.session.get.assert_not_called()


@pytest.mark.parametrize("status", [204, 206, 301])
def test_txt_refuses_partial_or_redirected_responses(response: MagicMock, status: int) -> None:
    """The domain policy must never parse a partial or redirected HTTP body."""
    response.status_code = status
    with pytest.raises(NetworkServiceError, match="HTTP"):
        NetworkService().make_text_request(_URL)


@pytest.mark.parametrize("declared", [True, False])
def test_txt_download_limits_content_length_and_stream(response: MagicMock, declared: bool) -> None:
    """A server without a length header still cannot overflow the byte bound."""
    if declared:
        response.headers = {"Content-Length": "20"}
    with pytest.raises(NetworkServiceError, match="max size"):
        NetworkService().make_text_request(_URL, max_response_size=10)
    response.__exit__.assert_called_once()
    response.session.__exit__.assert_called_once()


def test_txt_download_refuses_non_utf8(response: MagicMock) -> None:
    """Decoding errors cannot become a silently altered list."""
    response.iter_content.return_value = [b"\xff"]
    with pytest.raises(NetworkServiceError, match="UTF-8"):
        NetworkService().make_text_request(_URL)


def test_txt_streaming_deadline(response: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Successful chunks must not let the stream run past the deadline."""
    times = iter([0, 31])
    monkeypatch.setattr(network.time, "monotonic", lambda: next(times))
    with pytest.raises(NetworkServiceError, match="deadline"):
        NetworkService().make_text_request(_URL, timeout=30)


@pytest.mark.parametrize("exception", [Timeout("slow"), ConnectionError("down")])
def test_txt_network_errors_use_shared_exception(response: MagicMock, exception: Exception) -> None:
    """Arena receives the existing service error for retryable HTTP failures."""
    response.session.get.side_effect = exception
    with pytest.raises(NetworkServiceError):
        NetworkService().make_text_request(_URL)
    response.session.__exit__.assert_called_once()


def test_txt_http_error_uses_existing_mapping(response: MagicMock) -> None:
    """HTTP failures retain the established shared diagnostic format."""
    response.status_code = 503
    response.reason = "Unavailable"
    response.raise_for_status.side_effect = HTTPError(response=response)
    with pytest.raises(NetworkServiceError, match="Server error 503"):
        NetworkService().make_text_request(_URL)


def test_json_error_details_are_read_before_response_closes(response: MagicMock) -> None:
    """Common resource cleanup must preserve provider diagnostic details."""
    response.status_code = 400
    response.reason = "Bad request"
    response.raise_for_status.side_effect = HTTPError(response=response)

    def provider_error() -> dict[str, str]:
        response.__exit__.assert_not_called()
        return {"error": "invalid parameter"}

    response.json.side_effect = provider_error
    with pytest.raises(NetworkServiceError, match="invalid parameter"):
        NetworkService().make_json_request(_URL)
    response.__exit__.assert_called_once()


@pytest.mark.parametrize("timeout,size", [(0, 100), (10, 0)])
def test_txt_download_bounds_must_be_positive(response: MagicMock, timeout: int, size: int) -> None:
    """Reject unusable bounds without opening a connection."""
    with pytest.raises(ValueError):
        NetworkService().make_text_request(_URL, timeout=timeout, max_response_size=size)
    response.session.get.assert_not_called()


def test_json_path_still_uses_shared_stream_and_json_contract(response: MagicMock) -> None:
    """Extracting shared streaming must preserve existing JSON consumers."""
    response.iter_content.return_value = [b'{"success":', b"true}"]
    assert NetworkService().make_json_request(_URL) == {"success": True}
    assert response.session.get.call_args.kwargs["allow_redirects"] is True
    assert response.session.get.call_args.kwargs["headers"]["Accept"] == "application/json"


@pytest.mark.parametrize("content", [b"[]", b"not-json"])
def test_json_path_preserves_parsing_errors(response: MagicMock, content: bytes) -> None:
    """A shared downloader must not relax the JSON-object contract."""
    response.iter_content.return_value = [content]
    with pytest.raises(NetworkServiceError):
        NetworkService().make_json_request(_URL)
