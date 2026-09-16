#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Pin the control API's refusal of an incompatible control client.

The Android remote is hand-distributed, so an operator's phone and the deployed
animator drift apart on their own. Before this gate, a stale remote failed
somewhere in the lease flow with a ``422`` indistinguishable from a genuine
ownership failure -- on stage, mid-ceremony, the operator read "you lost
control" when the real problem was the APK.

Two properties here are load-bearing and must never regress:

* ``GET /control/state`` stays reachable for a refused client, so the ceremony
  still renders read-only instead of going dark in front of an audience; and
* the refusal is *stated*, never ambiguous -- it happens in a dependency, before
  any handler or fenced save, so nothing was applied and the operator's pad keeps
  its recovery actions.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from animator.config import settings
from animator.models.client_version import CLIENT_VERSION_ERROR_CODE, CLIENT_VERSION_MAX_LENGTH
from tests.animator._fake_reveal_store import FakeRevealStoreClient as FakeValkey
from tests.animator.test_control_routes import _auth, _build_app, _client, _records, _seed
from web.models.users import UberAdmin

pytestmark = pytest.mark.asyncio

_SERVER = "22.4.1"


@pytest.fixture(autouse=True)
def _control_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the control kill switch for every case in this module."""
    monkeypatch.setattr(settings, "ENABLE_CONTROL", True)


@pytest.fixture
def _server_version(monkeypatch: pytest.MonkeyPatch) -> str:
    """Pin the server version the gate compares against."""
    monkeypatch.setattr("animator.dependencies.SERVER_VERSION", _SERVER)
    return _SERVER


@pytest.mark.parametrize("client_version", ["22.4.1", "22.0.0", "22.99.99", "v22.4.1", "22.4.1-debug"])
async def test_a_matching_major_claims_the_lease(
    session: AsyncSession,
    uberadmin: UberAdmin,
    _server_version: str,
    client_version: str,
) -> None:
    """Minor and patch drift is accepted, which is the point of the rule.

    The workspace version bumps for changes anywhere in the monorepo -- web,
    arena, autojudge -- so requiring equality would brick every installed remote
    on every release.
    """
    fixture = await _seed(session, uberadmin)
    app = _build_app(session.bind, FakeValkey(bootstrap_controller_leases=False))  # type: ignore[arg-type]

    async with _client(app) as client:
        claimed = await client.post(
            f"{fixture.url}/controller-lease/claim",
            headers=_auth(fixture.global_token, client_version),
        )

    assert claimed.status_code == 200
    assert claimed.json()["status"] == "claimed"


async def test_a_different_major_is_refused_with_a_machine_readable_426(
    session: AsyncSession,
    uberadmin: UberAdmin,
    _server_version: str,
) -> None:
    """The refusal names both sides and carries a code, not just prose.

    The code is what lets the remote show "install the current app" instead of
    the lease banner; the versions are what a support screenshot needs.
    """
    fixture = await _seed(session, uberadmin)
    app = _build_app(session.bind, FakeValkey(bootstrap_controller_leases=False))  # type: ignore[arg-type]

    async with _client(app) as client:
        refused = await client.post(
            f"{fixture.url}/controller-lease/claim",
            headers=_auth(fixture.global_token, "21.2.0"),
        )

    assert refused.status_code == 426
    payload = refused.json()
    assert payload["code"] == CLIENT_VERSION_ERROR_CODE
    assert payload["server_version"] == _SERVER
    assert payload["required_major"] == 22
    assert payload["client_version"] == "21.2.0"
    assert isinstance(payload["detail"], str)
    # Retrying cannot help, and there is no protocol to upgrade to.
    assert "Retry-After" not in refused.headers
    assert "Upgrade" not in refused.headers


@pytest.mark.parametrize(
    "client_version",
    [None, "dev", "22garbage", "2" * (CLIENT_VERSION_MAX_LENGTH + 1)],
)
async def test_an_unverifiable_client_is_refused_as_426_and_never_422(
    session: AsyncSession,
    uberadmin: UberAdmin,
    _server_version: str,
    client_version: str | None,
) -> None:
    """Absent, malformed, and over-long versions all land on the same answer.

    ``422`` would be the easy outcome here -- it is what a declarative header
    constraint produces -- and it is exactly the ambiguity this gate removes, so
    the header carries no declarative constraint and every unverifiable claim is
    answered by the authored refusal instead.
    """
    fixture = await _seed(session, uberadmin)
    app = _build_app(session.bind, FakeValkey(bootstrap_controller_leases=False))  # type: ignore[arg-type]

    async with _client(app) as client:
        refused = await client.post(
            f"{fixture.url}/controller-lease/claim",
            headers=_auth(fixture.global_token, client_version),
        )

    assert refused.status_code == 426
    payload = refused.json()
    assert payload["code"] == CLIENT_VERSION_ERROR_CODE
    if client_version is not None and len(client_version) > CLIENT_VERSION_MAX_LENGTH:
        assert payload["client_version"] == f"{client_version[:CLIENT_VERSION_MAX_LENGTH]}..."


async def test_takeover_is_gated_exactly_like_claim(
    session: AsyncSession,
    uberadmin: UberAdmin,
    _server_version: str,
) -> None:
    """Without this the gate is bypassable in two taps from the remote's UI."""
    fixture = await _seed(session, uberadmin)
    app = _build_app(session.bind, FakeValkey(bootstrap_controller_leases=False))  # type: ignore[arg-type]

    async with _client(app) as client:
        refused = await client.post(
            f"{fixture.url}/controller-lease/takeover",
            headers=_auth(fixture.global_token, "21.2.0"),
        )

    assert refused.status_code == 426
    assert refused.json()["code"] == CLIENT_VERSION_ERROR_CODE


async def test_heartbeat_and_release_survive_a_server_upgrade_mid_ceremony(
    session: AsyncSession,
    uberadmin: UberAdmin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lease already held keeps renewing after a rolling deploy.

    Refusing the renewal would drop command authority in the middle of a live
    reveal, which is the on-stage failure this whole change exists to prevent.
    Refusing the release would strand the lease for its full TTL and block the
    operator's replacement panel. The next ``claim`` is where the refusal lands.
    """
    fixture = await _seed(session, uberadmin)
    app = _build_app(session.bind, FakeValkey(bootstrap_controller_leases=False))  # type: ignore[arg-type]
    headers = _auth(fixture.global_token, "21.2.0")
    lease_url = f"{fixture.url}/controller-lease"

    monkeypatch.setattr("animator.dependencies.SERVER_VERSION", "21.9.0")
    async with _client(app) as client:
        claimed = await client.post(f"{lease_url}/claim", headers=headers)
        monkeypatch.setattr("animator.dependencies.SERVER_VERSION", "22.0.0")
        renewed = await client.post(f"{lease_url}/heartbeat", headers=headers)
        released = await client.post(f"{lease_url}/release", headers=headers)
        reclaimed = await client.post(f"{lease_url}/claim", headers=headers)

    assert claimed.status_code == 200
    assert renewed.status_code == 200
    assert released.status_code == 200
    assert reclaimed.status_code == 426


async def test_control_state_stays_reachable_for_a_refused_client(
    session: AsyncSession,
    uberadmin: UberAdmin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read-only ceremony view must never go dark on a version mismatch.

    This is the criterion that matters most on stage: an operator whose app is
    out of date still sees the standings, and is told to update, rather than
    being handed a dead screen. The sequence is the real one -- a ceremony is
    running when the animator is upgraded underneath the operator's phone.
    """
    fixture = await _seed(session, uberadmin)
    app = _build_app(session.bind, FakeValkey(bootstrap_controller_leases=True))  # type: ignore[arg-type]
    headers = _auth(fixture.global_token, "21.2.0")

    monkeypatch.setattr("animator.dependencies.SERVER_VERSION", "21.2.0")
    async with _client(app) as client:
        started = await client.post(f"{fixture.url}/start-reveal", json={}, headers=headers)
        monkeypatch.setattr("animator.dependencies.SERVER_VERSION", _SERVER)
        refused = await client.post(f"{fixture.url}/controller-lease/claim", headers=headers)
        state = await client.get(f"{fixture.url}/state", headers=headers)
        unversioned = await client.get(f"{fixture.url}/state", headers=_auth(fixture.global_token, None))

    assert started.status_code == 200
    assert refused.status_code == 426
    assert state.status_code == 200
    assert state.json()["teams"] == started.json()["teams"]
    # The state read never carried a controller id either, so it has no reason
    # to care about a version header the refused client may not even send.
    assert unversioned.status_code == 200


async def test_a_bad_credential_answers_before_the_version_is_considered(
    session: AsyncSession,
    uberadmin: UberAdmin,
    _server_version: str,
) -> None:
    """An unauthenticated caller can never read the server's version.

    The compatibility dependency takes the operator scope as a *sub-dependency*
    precisely so the credential resolves first; otherwise the refusal body would
    become an unauthenticated version probe, and the animator's rule that its
    refusals are indistinguishable would be gone.
    """
    fixture = await _seed(session, uberadmin)
    app = _build_app(session.bind, FakeValkey(bootstrap_controller_leases=False))  # type: ignore[arg-type]

    async with _client(app) as client:
        refused = await client.post(
            f"{fixture.url}/controller-lease/claim",
            headers=_auth("not-a-real-operator-token", "21.2.0"),
        )

    assert refused.status_code == 403
    assert _SERVER not in refused.text


async def test_the_refusal_is_audited_once_and_names_no_credential(
    session: AsyncSession,
    uberadmin: UberAdmin,
    _server_version: str,
) -> None:
    """One audit line, with the outcome that distinguishes it from a lease loss."""
    fixture = await _seed(session, uberadmin)
    app = _build_app(session.bind, FakeValkey(bootstrap_controller_leases=False))  # type: ignore[arg-type]

    with _records() as records:
        async with _client(app) as client:
            refused = await client.post(
                f"{fixture.url}/controller-lease/claim",
                headers=_auth(fixture.global_token, "21.2.0"),
            )

    assert refused.status_code == 426
    attempts = [record.getMessage() for record in records if "animator_control_attempt" in record.getMessage()]
    assert len(attempts) == 1
    assert f"outcome={CLIENT_VERSION_ERROR_CODE}" in attempts[0]
    assert "status=426" in attempts[0]
    assert fixture.global_token not in attempts[0]
