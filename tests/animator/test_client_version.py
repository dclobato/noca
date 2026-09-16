#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Pin the control-client compatibility rule itself, with no app in the way.

The gate's whole value is that it answers *unverifiable* differently from
*compatible*, so the grammar's negative cases matter at least as much as its
positive ones: a rule that read ``22garbage`` as major 22 would admit exactly the
client it exists to refuse.
"""

from __future__ import annotations

import pytest

from animator.models.client_version import (
    CLIENT_VERSION_MAX_LENGTH,
    ClientVersionUnsupportedError,
    client_is_compatible,
    client_version_for_response,
    incompatibility_detail,
    major_of,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("21", 21),
        ("21.2", 21),
        ("21.2.0", 21),
        ("v21.2.0", 21),
        ("  21.2.0  ", 21),
        ("21.2.0-debug", 21),  # the Android debug variant's versionNameSuffix
        ("21.2.0+build7", 21),
        ("21.2.0.dev1", 21),
        ("0.1.0", 0),
    ],
)
def test_major_of_reads_the_versions_the_clients_actually_build(raw: str, expected: int) -> None:
    """Every version either shipped client can produce parses to its major."""
    assert major_of(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "dev",
        "22garbage",
        "22..",
        "22  nonsense",
        "x.y.z",
        "-1.0.0",
        "9" * 40,
        "2" * (CLIENT_VERSION_MAX_LENGTH + 1),
    ],
)
def test_major_of_refuses_anything_it_cannot_verify(raw: str | None) -> None:
    """A value that is absent, over-long, or not a version has no major.

    The three ``22`` cases are the reason the grammar is a full match: a
    leading-digit rule would call each of them major 22 and wave it through.
    """
    assert major_of(raw) is None


@pytest.mark.parametrize(
    ("client", "server", "compatible"),
    [
        ("21.2.0", "21.2.0", True),
        ("21.2.0", "21.9.4", True),
        ("21.0.0", "21.0.99", True),
        ("21.2.0-debug", "21.2.0", True),
        ("20.9.9", "21.0.0", False),
        ("22.0.0", "21.9.9", False),
        (None, "21.0.0", False),
        ("dev", "21.0.0", False),
        ("22garbage", "22.0.0", False),
    ],
)
def test_client_is_compatible_compares_only_the_major(client: str | None, server: str, compatible: bool) -> None:
    """Minor and patch drift freely; the major is the contract."""
    assert client_is_compatible(client, server) is compatible


@pytest.mark.parametrize("client", ["21.2.0", "99.0.0", "dev", None])
def test_an_unversioned_server_never_enforces(client: str | None) -> None:
    """A source checkout has no major to compare, so it refuses nobody.

    The asymmetry is deliberate: enforcing from a ``dev`` server would lock a
    developer out of the control panel they are working on.
    """
    assert client_is_compatible(client, "dev") is True


def test_the_detail_tells_an_old_client_to_update() -> None:
    """A client behind the server is told to install the current app."""
    detail = incompatibility_detail("21.2.0", "22.0.1")
    assert "21.2.0" in detail
    assert "22.0.1" in detail
    assert "Install the current control app." in detail


def test_the_detail_tells_a_new_client_the_server_is_behind() -> None:
    """Compatibility is symmetric, so the remedy must point the right way.

    A ``23.x`` remote against a ``22.x`` animator cannot be fixed by installing
    a newer app, and telling its operator to do so sends them looking for an
    APK that does not exist.
    """
    detail = incompatibility_detail("23.0.0", "22.0.1")
    assert "upgrade the animator" in detail
    assert "Install the current control app." not in detail


def test_the_detail_says_so_when_the_client_stated_nothing() -> None:
    """A silent client is named as such rather than given a fake version."""
    detail = incompatibility_detail(None, "22.0.1")
    assert "stated no version" in detail
    assert "22.0.1" in detail


def test_an_unparseable_client_version_gets_no_direction() -> None:
    """With no major on one side there is no side to point at."""
    detail = incompatibility_detail("22garbage", "22.0.1")
    assert "22garbage" in detail
    assert "Install the current control app." not in detail
    assert "upgrade the animator" not in detail


def test_an_over_long_version_is_truncated_out_of_the_detail() -> None:
    """The refusal echoes the caller's claim, but never unboundedly."""
    detail = incompatibility_detail("2" * 500, "22.0.1")
    assert len(detail) < 300
    assert "..." in detail


def test_an_over_long_version_is_bounded_before_it_reaches_the_response() -> None:
    """An authenticated caller cannot reflect an unbounded header value."""
    raw = "2" * 500
    reflected = client_version_for_response(raw)
    assert reflected == f"{raw[:CLIENT_VERSION_MAX_LENGTH]}..."


def test_the_refusal_carries_both_versions_and_a_426() -> None:
    """The handler reads both off the exception, so both must survive it."""
    error = ClientVersionUnsupportedError(client_version="21.2.0", server_version="22.0.1")
    assert error.status_code == 426
    assert error.client_version == "21.2.0"
    assert error.server_version == "22.0.1"
    assert isinstance(error.detail, str)
