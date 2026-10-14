#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Round-trip tests for the shared connection URL builders.

A credential containing ``@``, ``:``, ``/`` or ``#`` used to change which part
of the URL was parsed as the host. These tests prove the built URLs decode
back to the original credentials through the same parsers the application
uses, and that every module's ``Settings`` delegates to the shared builders.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest
import valkey.asyncio as aivalkey
from sqlalchemy.engine import make_url

from shared.connection_urls import build_database_url, build_valkey_url

_TRICKY = [
    "with@at",
    "with:colon",
    "with/slash",
    "with#hash",
    "with%percent",
    "with space",
    "with?question",
    "with&amp",
    "with=equal",
    "with+plus",
    "a@b:c/d#e%f g?h&i=j+k",
]


def _assert_db_round_trip(url: str, user: str, password: str, name: str = "noca") -> None:
    """The URL must parse back to the exact credentials and database name."""
    parsed = make_url(url)
    assert parsed.username == user
    assert parsed.password == password
    assert parsed.host == "db"
    assert parsed.port == 5432
    assert parsed.database == name


def _assert_valkey_round_trip(url: str, user: str | None, password: str | None) -> None:
    """The URL must parse back to the exact credentials through valkey's own parser."""
    pool = aivalkey.ConnectionPool.from_url(url)
    assert pool.connection_kwargs.get("host") == "valkey"
    assert pool.connection_kwargs.get("port") == 6379
    assert pool.connection_kwargs.get("db") == 3
    assert pool.connection_kwargs.get("username") == user
    assert pool.connection_kwargs.get("password") == password


@pytest.mark.parametrize("credential", _TRICKY)
def test_database_url_round_trips_reserved_characters(credential: str) -> None:
    """Reserved characters in the user or password survive make_url unchanged."""
    _assert_db_round_trip(build_database_url(credential, "p", "db", 5432, "noca"), credential, "p")
    _assert_db_round_trip(build_database_url("u", credential, "db", 5432, "noca"), "u", credential)


def test_database_url_keeps_the_legacy_format_for_plain_credentials() -> None:
    """Credentials without reserved characters produce the exact historical URL."""
    assert build_database_url("u", "p", "db", 5432, "noca") == "postgresql+asyncpg://u:p@db:5432/noca"


def test_database_url_does_not_encode_the_database_name() -> None:
    """SQLAlchemy does not decode %2F in the path, so the name stays verbatim."""
    assert build_database_url("u", "p", "db", 5432, "na/me").endswith("/na/me")


@pytest.mark.parametrize("credential", _TRICKY)
def test_valkey_url_round_trips_reserved_characters(credential: str) -> None:
    """Reserved characters in the user or password survive from_url unchanged."""
    _assert_valkey_round_trip(build_valkey_url("valkey", 6379, 3, credential, "p"), credential, "p")
    _assert_valkey_round_trip(build_valkey_url("valkey", 6379, 3, "u", credential), "u", credential)
    _assert_valkey_round_trip(build_valkey_url("valkey", 6379, 3, password=credential), None, credential)


def test_valkey_url_keeps_the_legacy_format_for_plain_credentials() -> None:
    """Credentials without reserved characters produce the exact historical URLs."""
    assert build_valkey_url("valkey", 6379, 0) == "redis://valkey:6379/0"
    assert build_valkey_url("valkey", 6379, 0, password="s") == "redis://:s@valkey:6379/0"
    assert build_valkey_url("valkey", 6379, 0, "a", "s") == "redis://a:s@valkey:6379/0"


def test_valkey_url_drops_a_user_without_password() -> None:
    """A user without a password is meaningless to the Redis protocol."""
    assert build_valkey_url("valkey", 6379, 0, user="only-user") == "redis://valkey:6379/0"


# ---------------------------------------------------------------------------
# Every module's Settings must delegate to the shared builders
# ---------------------------------------------------------------------------

_NASTY_USER = "u@s:r/v#% ?&=+x"
_NASTY_PASSWORD = "p@s:w/r#% ?&=+y"

# Extra required fields per module, plus the key style its DB/Valkey fields use
# (autojudge declares validation_alias="NOCA_*" on the shared infrastructure).
_MODULE_KWARGS: dict[str, dict[str, Any]] = {
    "web.config": {
        "JWT_SECRET_KEY": "test-secret-key-with-at-least-32-bytes!",
        "NOCA_WEB_PROBLEM_STATEMENT_DIR": "/tmp",
        "NOCA_PROBLEM_TESTCASE_DIR": "/tmp",
    },
    "arena.config": {
        "JWT_SECRET_KEY": "test-secret-key-with-at-least-32-bytes!",
        "NOCA_PROBLEM_TESTCASE_DIR": "/tmp",
    },
    "autojudge.config": {"NOCA_PROBLEM_TESTCASE_DIR": "/tmp"},
    "rating.config": {},
    "aiassistant.config": {},
    "mailer.config": {},
    "animator.config": {},
}

_VALKEY_ONLY_MODULE_KWARGS: dict[str, dict[str, Any]] = {
    "renderer.config": {"SPOOL_DIR": "/tmp/noca-test-spool"},
    "healthmonitor.config": {},
}


def _credential_kwargs(module: str, user: str, password: str) -> dict[str, Any]:
    """DB/Valkey credentials keyed the way the module's Settings expects them."""
    prefix = "NOCA_" if module == "autojudge.config" else ""
    return {
        f"{prefix}DB_USER": user,
        f"{prefix}DB_PASSWORD": password,
        f"{prefix}DB_SERVER": "db",
        f"{prefix}DB_NAME": "noca",
        f"{prefix}VALKEY_SERVER": "valkey",
        f"{prefix}VALKEY_PORT": 6379,
        f"{prefix}VALKEY_DB": 3,
        f"{prefix}VALKEY_USER": user,
        f"{prefix}VALKEY_PASSWORD": password,
    }


def _settings(module: str, extras: dict[str, Any]) -> Any:
    """Instantiate a module's Settings from init values (which outrank the environment)."""
    settings_class = importlib.import_module(module).Settings
    return settings_class(
        _env_file=None,
        **{**_credential_kwargs(module, _NASTY_USER, _NASTY_PASSWORD), **extras},
    )


@pytest.mark.parametrize("module", sorted(_MODULE_KWARGS))
def test_module_settings_round_trip_the_database_url(module: str) -> None:
    """db_url of each database-backed module survives make_url with nasty credentials."""
    _assert_db_round_trip(_settings(module, _MODULE_KWARGS[module]).db_url, _NASTY_USER, _NASTY_PASSWORD)


@pytest.mark.parametrize("module", sorted({**_MODULE_KWARGS, **_VALKEY_ONLY_MODULE_KWARGS}))
def test_module_settings_round_trip_the_valkey_url(module: str) -> None:
    """valkey_url of every module survives from_url with nasty credentials."""
    extras = {**_MODULE_KWARGS, **_VALKEY_ONLY_MODULE_KWARGS}[module]
    _assert_valkey_round_trip(_settings(module, extras).valkey_url, _NASTY_USER, _NASTY_PASSWORD)
