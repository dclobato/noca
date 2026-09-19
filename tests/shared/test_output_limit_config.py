#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from __future__ import annotations

import os
from pathlib import Path

import pytest

from arena.config import Settings as ArenaSettings
from autojudge.config import Settings as AutojudgeSettings
from web.config import Settings as WebSettings


def test_shared_output_ceiling_resolves_identically(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Web, Arena, and Autojudge must read the exact same environment name."""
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
        "NOCA_JUDGE_OUTPUT_LIMIT_BYTES": "123456",
    }
    for key, value in required.items():
        monkeypatch.setenv(key, value)

    assert WebSettings(_env_file=None).OUTPUT_LIMIT_BYTES == 123456  # type: ignore[call-arg]
    assert ArenaSettings(_env_file=None).OUTPUT_LIMIT_BYTES == 123456  # type: ignore[call-arg]
    assert AutojudgeSettings(_env_file=None).OUTPUT_LIMIT_BYTES == 123456  # type: ignore[call-arg]
