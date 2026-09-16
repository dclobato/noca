#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Control-client version wire constants and the compatibility rule.

Both shipped controllers -- the browser panel and the Android remote -- derive
their version from the workspace's single ``pyproject.toml``, so they and the
server speak the same version vocabulary. The **major** component is the
compatibility unit for the control API: a breaking control-API change ships with
a major bump, while the routine releases that bump the workspace for reasons
elsewhere in the monorepo leave every installed remote working.

This module is the single source of truth for the header name, the error code,
and the comparison. ``tests/animator/test_remote_client_contract.py`` pins the
Kotlin client against the constants defined here.
"""

from __future__ import annotations

import re
from typing import Final

from fastapi import HTTPException

CLIENT_VERSION_HEADER: Final = "X-Animator-Client-Version"
"""Header each control client sends with its own release version."""

CLIENT_VERSION_MAX_LENGTH: Final = 64
"""Longest header value considered at all; anything longer is unparseable.

Enforced inside the dependency rather than declared on the ``Header``, because a
declarative constraint fails as ``422`` before the body runs -- the very status
this gate exists to stop conflating with a genuine ownership failure.
"""

CLIENT_VERSION_ERROR_CODE: Final = "client_version_unsupported"
"""Machine-readable code in the refusal body, so a client can tell an
incompatible version apart from a lost lease."""

CLIENT_VERSION_STATUS: Final = 426
"""Status for an incompatible control client.

A deliberate nonstandard use: RFC 9110 15.5.22 scopes ``426`` to *protocol*
upgrades and expects an ``Upgrade`` header naming the protocol. An application
major is not a protocol token, so no ``Upgrade`` header is sent -- inventing one
would be worse than the deviation. The alternatives were weighed and rejected:
``409`` already means "another controller owns this" on this very route, and
overloading it is exactly the ambiguity being removed.
"""

_VERSION_RE: Final = re.compile(r"^v?(\d{1,9})(?:\.\d{1,9})*(?:[-+.][0-9A-Za-z][0-9A-Za-z.+-]*)?$")
"""Full-match version grammar.

Deliberately a full match rather than a leading-digits prefix: a prefix rule
would read ``22garbage`` or ``22..`` as major 22 and let an unverifiable claim
pass, which is precisely what this gate refuses. It admits the forms the two
clients actually produce -- ``21.2.0``, the Android debug variant's
``21.2.0-debug``, and a local ``21.2.0.dev1`` or ``21.2.0+build7``.
"""


def major_of(raw: str | None) -> int | None:
    """Return the major component of a version string.

    Args:
        raw: A version as a client or the server states it, or ``None``.

    Returns:
        The major component, or ``None`` when the value is absent, over-long, or
        not a version this server recognizes.
    """
    if raw is None:
        return None
    candidate = raw.strip()
    if not candidate or len(candidate) > CLIENT_VERSION_MAX_LENGTH:
        return None
    match = _VERSION_RE.match(candidate)
    if match is None:
        return None
    return int(match.group(1))


def client_is_compatible(client_raw: str | None, server_raw: str) -> bool:
    """Return whether a control client may take command authority here.

    The rule is deliberately asymmetric. A **server** that cannot state its own
    major -- a source checkout with no installed distribution metadata, whose
    version is ``dev`` -- disables the gate rather than locking a developer out
    of their own control panel. A **client** whose version is missing, over-long,
    or unparseable is refused: an unverifiable claim cannot be shown compatible.

    Args:
        client_raw: The client's ``X-Animator-Client-Version`` header, if any.
        server_raw: This server's own version.

    Returns:
        ``True`` when the two share a major component, or when the server has no
        parseable version of its own.
    """
    server_major = major_of(server_raw)
    if server_major is None:
        return True
    return major_of(client_raw) == server_major


def client_version_for_response(client_raw: str | None) -> str | None:
    """Bound a caller-supplied version before reflecting it in a response.

    Args:
        client_raw: The client's stated version, if any.

    Returns:
        The original value when it fits the wire limit, a truncated value when
        it does not, or ``None`` when no header was sent.
    """
    if client_raw is None or len(client_raw) <= CLIENT_VERSION_MAX_LENGTH:
        return client_raw
    return f"{client_raw[:CLIENT_VERSION_MAX_LENGTH]}..."


def incompatibility_detail(client_raw: str | None, server_raw: str) -> str:
    """Build the human-readable refusal, pointing at the side that must move.

    Compatibility is symmetric, so a fixed "this app is too old, install the
    current one" misdirects the operator of a *newer* remote, who needs an
    upgraded server or an older build. The second sentence is therefore
    direction-aware, and is omitted when the client stated nothing parseable to
    take a direction from.

    Args:
        client_raw: The client's stated version, if any.
        server_raw: This server's own version.

    Returns:
        A sentence naming both versions, plus the remedy when one is implied.
    """
    if client_raw is None or not client_raw.strip():
        return (
            f"This control client stated no version; the animator is version {server_raw}. "
            "Install the control app that ships with this animator."
        )
    stated = client_version_for_response(client_raw)
    assert stated is not None
    opening = (
        f"This control client is version {stated.strip()}; the animator is version {server_raw}. "
        "They must share the same major version."
    )
    client_major = major_of(client_raw)
    server_major = major_of(server_raw)
    if client_major is None or server_major is None:
        return opening
    if client_major < server_major:
        return f"{opening} Install the current control app."
    return f"{opening} This animator is older than the control app; upgrade the animator or use the matching app."


class ClientVersionUnsupportedError(HTTPException):
    """A control client whose major version this server cannot accept.

    Subclasses :class:`~fastapi.HTTPException` on purpose: ``ControlAuditRoute``
    audits an ``HTTPException`` by its status and forces anything else to
    ``500``, so a refusal raised as a fresh exception type would be recorded as
    an internal error rather than as the stated refusal it is.
    """

    def __init__(self, *, client_version: str | None, server_version: str) -> None:
        """Build the refusal, remembering both versions for the response body.

        Args:
            client_version: The version the client stated, if any.
            server_version: This server's own version.
        """
        super().__init__(
            status_code=CLIENT_VERSION_STATUS,
            detail=incompatibility_detail(client_version, server_version),
        )
        self.client_version = client_version_for_response(client_version)
        self.server_version = server_version
