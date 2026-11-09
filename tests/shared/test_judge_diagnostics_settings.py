#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``NOCA_JUDGE_DIAGNOSTICS_*`` settings in Web and Arena: defaults and bounds (#358)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError
from pydantic_settings import BaseSettings

from arena.config import Settings as ArenaSettings
from web.config import Settings as WebSettings

SETTINGS_CLASSES = [pytest.param(WebSettings, id="web"), pytest.param(ArenaSettings, id="arena")]


def _make(cls: type[BaseSettings], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **extra: str) -> BaseSettings:
    for key in list(os.environ):
        if key.startswith("NOCA_"):
            monkeypatch.delenv(key, raising=False)
    required = {
        "NOCA_DB_USER": "user",
        "NOCA_DB_PASSWORD": "pass",
        "NOCA_DB_SERVER": "localhost",
        "NOCA_DB_NAME": "noca",
        "NOCA_JWT_SECRET_KEY": "secret",
        "NOCA_WEB_PROBLEM_STATEMENT_DIR": str(tmp_path),
        "NOCA_PROBLEM_TESTCASE_DIR": str(tmp_path),
    }
    for key, value in {**required, **extra}.items():
        monkeypatch.setenv(key, value)
    return cls(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("cls", SETTINGS_CLASSES)
def test_defaults(cls: type[BaseSettings], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = _make(cls, monkeypatch, tmp_path)
    assert settings.JUDGE_DIAGNOSTICS_RETENTION_DAYS == 90  # type: ignore[attr-defined]
    assert settings.JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS == 86400  # type: ignore[attr-defined]


@pytest.mark.parametrize("cls", SETTINGS_CLASSES)
def test_zero_disables_and_the_bounds_are_accepted(
    cls: type[BaseSettings], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _make(
        cls,
        monkeypatch,
        tmp_path,
        NOCA_JUDGE_DIAGNOSTICS_RETENTION_DAYS="0",
        NOCA_JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS="3600",
    )
    assert settings.JUDGE_DIAGNOSTICS_RETENTION_DAYS == 0  # type: ignore[attr-defined]
    assert settings.JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS == 3600  # type: ignore[attr-defined]
    upper = _make(
        cls,
        monkeypatch,
        tmp_path,
        NOCA_JUDGE_DIAGNOSTICS_RETENTION_DAYS="3650",
        NOCA_JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS="604800",
    )
    assert upper.JUDGE_DIAGNOSTICS_RETENTION_DAYS == 3650  # type: ignore[attr-defined]
    assert upper.JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS == 604800  # type: ignore[attr-defined]


@pytest.mark.parametrize("cls", SETTINGS_CLASSES)
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NOCA_JUDGE_DIAGNOSTICS_RETENTION_DAYS", "-1"),
        ("NOCA_JUDGE_DIAGNOSTICS_RETENTION_DAYS", "3651"),
        ("NOCA_JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS", "3599"),
        ("NOCA_JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS", "604801"),
    ],
)
def test_out_of_range_values_are_rejected(
    cls: type[BaseSettings], name: str, value: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ValidationError):
        _make(cls, monkeypatch, tmp_path, **{name: value})
