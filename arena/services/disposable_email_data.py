#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Domain parsing and immutable disposable-list snapshots."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

DOMAINS_URL = "https://raw.githubusercontent.com/disposable/disposable-email-domains/master/domains.txt"
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 30
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def normalize_domain(domain: str) -> str:
    """Return a lowercase ASCII domain, rejecting malformed DNS names.

    Args:
        domain: Unicode or ASCII DNS name.

    Returns:
        The normalized domain.

    Raises:
        ValueError: If the name is not a valid multi-label domain.
    """
    normalized = domain.strip().lower().encode("idna").decode("ascii")
    if (
        len(normalized) > 253
        or "." not in normalized
        or any(_DOMAIN_LABEL.fullmatch(label) is None for label in normalized.split("."))
    ):
        raise ValueError("Invalid disposable-list domain")
    return normalized


def parse_domains(content: bytes) -> frozenset[str]:
    """Parse a nonempty UTF-8 list without accepting partial or malformed data."""
    if len(content) > MAX_DOWNLOAD_BYTES:
        raise ValueError("Disposable domain list exceeds the download limit")
    domains = frozenset(
        normalize_domain(line)
        for line in content.decode("utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    if not domains:
        raise ValueError("Disposable domain list is empty")
    return domains


@dataclass(frozen=True, slots=True)
class DomainSnapshot:
    """An immutable domain set and its shared publication metadata."""

    domains: frozenset[str]
    version: str
    updated_at: float

    def to_json(self) -> str:
        """Serialize validated domains and publication metadata for Valkey."""
        return json.dumps(
            {"domains": sorted(self.domains), "version": self.version, "updated_at": self.updated_at},
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, payload: str) -> DomainSnapshot:
        """Validate and decode a snapshot read from Valkey."""
        data = json.loads(payload)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("version"), str)
            or not data["version"]
            or not isinstance(data.get("updated_at"), (int, float))
            or isinstance(data["updated_at"], bool)
            or not math.isfinite(data["updated_at"])
            or data["updated_at"] <= 0
            or not isinstance(data.get("domains"), list)
            or not data["domains"]
            or any(not isinstance(domain, str) for domain in data["domains"])
        ):
            raise ValueError("Invalid disposable domain snapshot")
        return cls(
            domains=frozenset(normalize_domain(domain) for domain in data["domains"]),
            version=data["version"],
            updated_at=float(data["updated_at"]),
        )
