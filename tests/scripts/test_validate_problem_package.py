#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``scripts/validate_problem_package.py`` accepts version-6 checker packages (#383)."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from scripts.validate_problem_package import main
from tests.shared._checker_package import checker_package_bytes


def test_a_v6_checker_package_validates_and_reports_its_rules(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "checker.zip"
    path.write_bytes(checker_package_bytes())

    assert main([str(path)]) == 0

    output = capsys.readouterr().out
    assert "format_version=6" in output
    assert "validator type: checker" in output
    assert "custom validator: python3" in output
    assert "checker semantics" not in output


def test_an_invalid_checker_package_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "checker.zip"
    with zipfile.ZipFile(io.BytesIO(checker_package_bytes())) as source, zipfile.ZipFile(path, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "problem.json":
                metadata = json.loads(content)
                metadata["custom_validator"] = None
                content = json.dumps(metadata).encode()
            target.writestr(name, content)

    assert main([str(path)]) == 1
    assert "custom_validator" in capsys.readouterr().err
