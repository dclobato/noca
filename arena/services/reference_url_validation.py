#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared HTTP(S) reference URL validation for Arena identities."""

_MAX_URL_LENGTH = 500


def validate_reference_url(value: str | None) -> str | None:
    """Strip and validate an optional reference URL."""
    if not value or not value.strip():
        return None
    stripped = value.strip()
    if len(stripped) > _MAX_URL_LENGTH:
        raise ValueError(f"URL must be at most {_MAX_URL_LENGTH} characters.")
    if not (stripped.startswith("http://") or stripped.startswith("https://")):
        raise ValueError("URL must start with http:// or https://.")
    return stripped
