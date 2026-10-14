#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Settings, healthcheck, console script and database factory of the worker."""

from __future__ import annotations

import logging
import shlex
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from shared.enumerations import Environment
from similarity import worker
from similarity.config import Settings, settings
from similarity.database import create_engine
from similarity.healthcheck import heartbeat_is_healthy, main

REPO_ROOT = Path(__file__).resolve().parents[3]
_BASE = {"DB_USER": "u", "DB_PASSWORD": "p", "DB_SERVER": "db", "DB_NAME": "noca"}


def _settings(**values: object) -> Settings:
    """Build settings from init values, which outrank the session's environment."""
    return Settings(_env_file=None, **{**_BASE, **values})  # type: ignore[arg-type]


def test_defaults_are_the_documented_ones() -> None:
    s = _settings()

    assert s.SIMILARITY_POLL_INTERVAL_SECONDS == 60
    assert s.SIMILARITY_DOLOS_EXECUTABLE == "dolos"
    assert s.SIMILARITY_ANALYSIS_TIMEOUT_SECONDS == 300
    assert s.SIMILARITY_PAUSE_RECONCILE_SECONDS == 60
    assert s.SIMILARITY_HEARTBEAT_FILE == "/tmp/similarity-heartbeat"
    assert s.db_url == "postgresql+asyncpg://u:p@db:5432/noca"


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("SIMILARITY_POLL_INTERVAL_SECONDS", 1),
        ("SIMILARITY_ANALYSIS_TIMEOUT_SECONDS", 0),
        ("SIMILARITY_PAUSE_RECONCILE_SECONDS", 4),
        ("SIMILARITY_DOLOS_EXECUTABLE", "  "),
        ("SIMILARITY_HEARTBEAT_FILE", "relative"),
    ],
)
def test_invalid_values_are_rejected(name: str, bad: object) -> None:
    with pytest.raises(ValidationError, match=name):
        _settings(**{name: bad})


def test_ttl_and_staleness_windows_must_outlast_their_intervals() -> None:
    with pytest.raises(ValidationError, match="PRESENCE_TTL"):
        _settings(SIMILARITY_PRESENCE_INTERVAL_SECONDS=30, SIMILARITY_PRESENCE_TTL_SECONDS=30)
    with pytest.raises(ValidationError, match="NONCE_TTL"):
        _settings(SIMILARITY_WORKER_COMMAND_FRESHNESS_SECONDS=30, SIMILARITY_WORKER_COMMAND_NONCE_TTL_SECONDS=30)
    with pytest.raises(ValidationError, match="HEARTBEAT_STALE"):
        _settings(SIMILARITY_HEARTBEAT_INTERVAL_SECONDS=10, SIMILARITY_HEARTBEAT_STALE_SECONDS=10)


def test_log_level_defaults_follow_the_environment() -> None:
    assert _settings(ENVIRONMENT=Environment.PRODUCTION, LOG_LEVEL=None).resolved_log_level == logging.INFO
    assert _settings(LOG_LEVEL="warning").resolved_log_level == logging.WARNING


def _heartbeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stale: float = 30.0) -> Path:
    heartbeat = tmp_path / "heartbeat"
    heartbeat.touch()
    monkeypatch.setattr(settings, "SIMILARITY_HEARTBEAT_FILE", str(heartbeat))
    monkeypatch.setattr(settings, "SIMILARITY_HEARTBEAT_STALE_SECONDS", stale)
    return heartbeat


def test_healthcheck_maps_the_heartbeat_to_an_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    heartbeat = _heartbeat(tmp_path, monkeypatch, stale=10.0)

    assert heartbeat_is_healthy(now=heartbeat.stat().st_mtime + 5) is True
    assert heartbeat_is_healthy(now=heartbeat.stat().st_mtime + 11) is False
    assert main() == 0
    heartbeat.unlink()
    assert main() == 1


def test_development_main_uses_the_command_reloader(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    watchfiles = ModuleType("watchfiles")

    def fake_run_process(*paths: str, **kwargs: Any) -> int:
        calls.append((paths, kwargs))
        raise KeyboardInterrupt

    watchfiles.run_process = fake_run_process  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "watchfiles", watchfiles)
    monkeypatch.setattr(settings, "ENVIRONMENT", Environment.DEVELOPMENT)

    worker.main()

    assert calls == [
        (
            ("similarity", "shared"),
            {
                "target": shlex.join(
                    [
                        sys.executable,
                        "-c",
                        "from similarity.worker import _run_similarity_process; _run_similarity_process()",
                    ]
                ),
                "target_type": "command",
            },
        )
    ]


def test_production_main_runs_the_process_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[bool] = []
    monkeypatch.setattr(settings, "ENVIRONMENT", Environment.PRODUCTION)
    monkeypatch.setattr(worker, "_run_similarity_process", lambda: ran.append(True))

    worker.main()

    assert ran == [True]


def test_the_console_script_points_at_the_worker() -> None:
    project = tomllib.loads((REPO_ROOT / "similarity" / "pyproject.toml").read_text(encoding="utf-8"))

    assert project["project"]["scripts"] == {"noca-similarity": "similarity.worker:main"}


@pytest.mark.asyncio
async def test_the_engine_logs_no_statement_or_bound_parameter_even_at_debug(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "participant-marker-4242"
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}")
    root = logging.getLogger()
    previous = root.level
    root.setLevel(logging.DEBUG)
    try:
        with caplog.at_level(logging.DEBUG):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT :value"), {"value": marker})
    finally:
        root.setLevel(previous)
        await engine.dispose()

    assert marker not in caplog.text
    assert engine.echo is False


_AWKWARD = "p@ss:w/rd#1%20?&=+ "


def test_database_credentials_with_reserved_characters_round_trip() -> None:
    from sqlalchemy.engine import make_url

    s = _settings(DB_USER="us@er:x", DB_PASSWORD=_AWKWARD)

    parsed = make_url(s.db_url)
    assert parsed.host == "db"
    assert parsed.username == "us@er:x"
    assert parsed.password == _AWKWARD
    assert parsed.database == "noca"
    assert parsed.port == 5432


def test_the_entrypoint_encodes_credentials_completely() -> None:
    """The readiness probe must encode "/" too, or it disagrees with the worker about the host."""
    source = (REPO_ROOT / "containers" / "similarity" / "entrypoint.sh").read_text(encoding="utf-8")

    assert 'quote(os.environ["NOCA_DB_USER"], safe="")' in source
    assert 'quote(os.environ["NOCA_DB_PASSWORD"], safe="")' in source
    assert "quote(user)" not in source and "quote(password)" not in source


def test_valkey_credentials_with_reserved_characters_round_trip() -> None:
    from valkey.asyncio import ConnectionPool

    s = _settings(VALKEY_USER="a@b", VALKEY_PASSWORD=_AWKWARD, VALKEY_SERVER="cache")

    kwargs = ConnectionPool.from_url(s.valkey_url).connection_kwargs
    assert kwargs["host"] == "cache"
    assert kwargs["username"] == "a@b"
    assert kwargs["password"] == _AWKWARD


def test_valkey_password_alone_is_encoded() -> None:
    from valkey.asyncio import ConnectionPool

    s = _settings(VALKEY_PASSWORD=_AWKWARD, VALKEY_SERVER="cache")

    kwargs = ConnectionPool.from_url(s.valkey_url).connection_kwargs
    assert kwargs["host"] == "cache"
    assert kwargs["password"] == _AWKWARD
