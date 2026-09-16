#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Route tests for the presence column and filter on ``GET /admin/users``.

Presence is Valkey state rather than a column, so the decisions under test are
about what the page does when that state is only partly available:

- the live population is read once and drives both the column and the filter, so
  the two can never disagree about a row
- an empty population is a real answer (nobody online), and filters accordingly
- presence switched off, a missing Valkey runtime, and an unreachable Valkey are
  all the *same* answer -- unknown -- and none of them may be rendered as
  "everybody offline": the filter is dropped and the page says so
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.models.arena_users import ArenaUser
from arena.services.admin_user_service import user_id_matches
from shared.enumerations import ArenaRole
from tests.arena.test_admin_users import _build_admin_app, _create_arena_user, _login_token

_NOTICE = "Presence tracking is unavailable"


class _FakePresenceValkey:
    """Answers the presence list script with a fixed population, or fails."""

    def __init__(self, online_ids: set[str] | None = None, *, fail: bool = False) -> None:
        self.online_ids = online_ids or set()
        self.fail = fail

    async def eval(self, script: str, numkeys: int, *args: str) -> list[str]:
        if self.fail:
            raise ConnectionError("valkey down")
        return sorted(self.online_ids)

    async def scan_keys(self, pattern: str) -> list[str]:
        """No lockouts; present so the profile page's lockout probe can run."""
        return []


async def _admin_and_two_users(session: AsyncSession) -> tuple[ArenaUser, ArenaUser, ArenaUser]:
    admin = await _create_arena_user(session, name="Admin", email="admin@test.example", role=ArenaRole.ARENA_ADMIN)
    here = await _create_arena_user(session, name="Here", email="here@test.example")
    away = await _create_arena_user(session, name="Away", email="away@test.example")
    await session.commit()
    return admin, here, away


async def _get_list(app: FastAPI, admin: ArenaUser, query: str = "") -> Response:
    token = _login_token(app, admin)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", cookies={"arena_access_token": token}
    ) as client:
        return await client.get(f"/admin/users{query}")


def _listed(response: Response) -> set[str]:
    """Return which of the three fixture accounts the page listed."""
    return {who for who in ("admin", "here", "away") if f"{who}@test.example" in response.text}


@pytest.mark.asyncio
async def test_the_list_marks_the_users_who_are_online(session: AsyncSession) -> None:
    app = _build_admin_app(session)
    admin, here, _away = await _admin_and_two_users(session)
    app.state.valkey_runtime = _FakePresenceValkey({here.id})

    response = await _get_list(app, admin)

    assert response.status_code == 200
    assert _NOTICE not in response.text
    # One green marker, for the one online account among the three listed.
    assert response.text.count('title="Online now"') == 1
    assert response.text.count('title="Offline"') == 2


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", {"admin", "here", "away"}),
        ("?online=1", {"here"}),
        ("?online=0", {"admin", "away"}),
        # Anything but the two documented values filters nothing, like the other filters.
        ("?online=sometimes", {"admin", "here", "away"}),
    ],
)
@pytest.mark.asyncio
async def test_the_presence_filter_selects_online_or_offline_accounts(
    session: AsyncSession, query: str, expected: set[str]
) -> None:
    app = _build_admin_app(session)
    admin, here, _away = await _admin_and_two_users(session)
    app.state.valkey_runtime = _FakePresenceValkey({here.id})

    response = await _get_list(app, admin, query)

    assert response.status_code == 200
    assert _listed(response) == expected


@pytest.mark.asyncio
async def test_nobody_online_is_a_real_answer_not_an_unavailable_one(session: AsyncSession) -> None:
    """An empty population filters honestly: no online rows, every offline row."""
    app = _build_admin_app(session)
    admin, _here, _away = await _admin_and_two_users(session)
    app.state.valkey_runtime = _FakePresenceValkey(set())

    online = await _get_list(app, admin, "?online=1")
    offline = await _get_list(app, admin, "?online=0")

    assert _NOTICE not in online.text
    assert _listed(online) == set()
    assert _listed(offline) == {"admin", "here", "away"}


@pytest.mark.asyncio
async def test_presence_switched_off_drops_the_filter_and_says_so(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing everyone as offline would be a confident wrong answer."""
    monkeypatch.setattr(settings, "PRESENCE_ENABLED", False)
    app = _build_admin_app(session)
    admin, here, _away = await _admin_and_two_users(session)
    app.state.valkey_runtime = _FakePresenceValkey({here.id})

    response = await _get_list(app, admin, "?online=1")

    assert response.status_code == 200
    assert _NOTICE in response.text
    assert _listed(response) == {"admin", "here", "away"}, "the filter must not be applied"
    assert 'title="Online now"' not in response.text
    assert 'title="Offline"' not in response.text


@pytest.mark.asyncio
async def test_an_unreachable_valkey_drops_the_filter_and_says_so(session: AsyncSession) -> None:
    app = _build_admin_app(session)
    admin, _here, _away = await _admin_and_two_users(session)
    app.state.valkey_runtime = _FakePresenceValkey(fail=True)

    response = await _get_list(app, admin, "?online=0")

    assert response.status_code == 200
    assert _NOTICE in response.text
    assert _listed(response) == {"admin", "here", "away"}


@pytest.mark.asyncio
async def test_a_missing_valkey_runtime_is_treated_as_unavailable(session: AsyncSession) -> None:
    """The Arena test apps carry no runtime at all; that must not 500 the page."""
    app = _build_admin_app(session)
    admin, _here, _away = await _admin_and_two_users(session)

    response = await _get_list(app, admin, "?online=1")

    assert response.status_code == 200
    assert _NOTICE in response.text
    assert _listed(response) == {"admin", "here", "away"}


@pytest.mark.asyncio
async def test_the_presence_filter_survives_a_round_trip_through_a_profile(session: AsyncSession) -> None:
    app = _build_admin_app(session)
    admin, here, _away = await _admin_and_two_users(session)
    app.state.valkey_runtime = _FakePresenceValkey({here.id})
    token = _login_token(app, admin)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", cookies={"arena_access_token": token}
    ) as client:
        listing = await client.get("/admin/users?online=1")
        profile = await client.get(f"/admin/users/{here.id}?online=1")

    assert "&online=1" in listing.text
    assert profile.status_code == 200
    assert "online=1" in profile.text


def _compiled(dialect_name: str, user_ids: set[str]) -> tuple[str, int]:
    """Compile the membership predicate for one dialect; return SQL and bind count."""
    dialect = {"postgresql": postgresql.dialect(), "sqlite": sqlite.dialect()}[dialect_name]
    compiled = user_id_matches(user_ids, dialect=dialect_name).compile(dialect=dialect)
    return str(compiled), len(compiled.construct_params())


def test_the_online_population_rides_postgresql_as_one_array_parameter() -> None:
    """The population is uncapped, so the statement must not grow a bind per id.

    ``IN (...)`` spends one parameter each, which would push the admin list past
    the driver's parameter limit — and 500 the page — precisely when the most
    users are online. The array form keeps the statement's shape fixed.
    """
    small_sql, small_binds = _compiled("postgresql", {"u1", "u2"})
    big_sql, big_binds = _compiled("postgresql", {f"u{n}" for n in range(5000)})

    assert "ANY" in small_sql
    assert small_binds == big_binds == 1, "the bind count must not depend on the population size"
    assert small_sql == big_sql, "the statement's shape must not depend on the population size"


def test_the_membership_predicate_stays_portable_off_postgresql() -> None:
    """SQLite (the test database) keeps the ordinary IN, which it can execute."""
    sql, _binds = _compiled("sqlite", {"u1", "u2"})

    assert "ANY" not in sql
    assert "IN" in sql


@pytest.mark.parametrize("dialect_name", ["postgresql", "sqlite"])
def test_an_empty_population_compiles_on_both_paths(dialect_name: str) -> None:
    """Nobody online must still produce a runnable predicate, not a crash."""
    sql, _binds = _compiled(dialect_name, set())

    assert sql
