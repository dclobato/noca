#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validation and bounded download of the upstream disposable-domain list."""

from __future__ import annotations

import json

import pytest

from arena.services import disposable_email_data as data


def test_domain_parser_normalizes_and_deduplicates() -> None:
    """Comments, casing, and IDNA must not produce distinct entries."""
    assert data.parse_domains("# upstream\n Mailinator.COM\nmailinator.com\nbücher.de\n\n".encode()) == frozenset(
        {"mailinator.com", "xn--bcher-kva.de"}
    )


@pytest.mark.parametrize(
    "content", [b"", b"# comment\n", b"<html>error</html>", b"mailinator.com\nnot a domain", b"\xff"]
)
def test_parser_refuses_invalid_lists(content: bytes) -> None:
    """A valid line must not hide malformed or partial upstream content."""
    with pytest.raises(ValueError):
        data.parse_domains(content)


@pytest.mark.parametrize("domain", ["com", "a..com", "-bad.com", "bad-.com", "http://example.com", "*.example.com"])
def test_parser_refuses_invalid_dns_names(domain: str) -> None:
    """Only concrete multi-label DNS names are usable for suffix matching."""
    with pytest.raises(ValueError):
        data.normalize_domain(domain)


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        [],
        {"version": "v", "domains": [], "updated_at": 1},
        {"version": "v", "domains": ["mailinator.com"], "updated_at": True},
        {"version": "v", "domains": ["mailinator.com"], "updated_at": float("nan")},
        {"version": "v", "domains": [123], "updated_at": 1},
        {"version": "v", "domains": ["<html>"], "updated_at": 1},
    ],
)
def test_snapshot_refuses_invalid_cached_data(snapshot: object) -> None:
    """Cached metadata and domain contents must both be usable."""
    with pytest.raises(ValueError):
        data.DomainSnapshot.from_json(json.dumps(snapshot))
