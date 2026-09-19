#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for aiassistant.batch_results error-line parsing.

OpenAI reports per-request batch failures in more than one JSONL shape; these
tests pin the message extraction for each of them.
"""

from __future__ import annotations

import pytest

from aiassistant.batch_results import describe_record_error


def test_describe_record_error_reads_top_level_error() -> None:
    """A validation failure raised before dispatch carries a top-level error."""
    record = {"custom_id": "sub-1", "error": {"message": "Invalid model", "code": "model_not_found"}}

    assert describe_record_error(record, "fallback") == "Invalid model (code=model_not_found)"


def test_describe_record_error_reads_nested_body_error() -> None:
    """An endpoint failure carries the detail under response.body.error with error=null."""
    record = {
        "custom_id": "sub-1",
        "response": {
            "status_code": 400,
            "body": {"error": {"message": "Context window exceeded", "type": "invalid_request_error"}},
        },
        "error": None,
    }

    described = describe_record_error(record, "Unknown per-request error")

    assert described == "Context window exceeded (type=invalid_request_error, status=400)"


def test_describe_record_error_prefers_top_level_over_nested() -> None:
    """When both slots are populated the top-level error wins."""
    record = {
        "error": {"message": "outer"},
        "response": {"body": {"error": {"message": "inner"}}},
    }

    assert describe_record_error(record, "fallback") == "outer"


def test_describe_record_error_reads_response_level_error() -> None:
    """Some lines put the error directly on the response object."""
    record = {"response": {"status_code": 429, "error": {"message": "Rate limited"}}}

    assert describe_record_error(record, "fallback") == "Rate limited (status=429)"


@pytest.mark.parametrize(
    "record",
    [
        {"custom_id": "sub-1"},
        {"custom_id": "sub-1", "error": None},
        {"custom_id": "sub-1", "error": {}},
        {"custom_id": "sub-1", "response": None},
        {"custom_id": "sub-1", "response": {"body": None}},
        {"custom_id": "sub-1", "error": "not-a-mapping"},
    ],
)
def test_describe_record_error_falls_back_when_no_message(record: dict) -> None:  # type: ignore[type-arg]
    """Lines without any usable error object fall back to the caller's default."""
    assert describe_record_error(record, "Unknown per-request error") == "Unknown per-request error"


def test_describe_record_error_keeps_status_with_fallback_message() -> None:
    """A status code is still reported when the line carries no message."""
    record = {"custom_id": "sub-1", "response": {"status_code": 500}, "error": None}

    assert describe_record_error(record, "Unknown per-request error") == "Unknown per-request error (status=500)"
