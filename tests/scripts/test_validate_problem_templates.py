#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The operator's tool for problem template overrides."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.validate_problem_templates import main
from shared.enumerations import StatementLanguage
from shared.services.problem_templates import ProblemTemplateKey, ProblemTemplateKind, baseline_marker


def test_list_names_every_template(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """Nine keys, each with its file name."""
    assert main([str(tmp_path), "--list"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 9
    assert "statement.pt\tstatement.pt.md" in lines


def test_export_writes_the_default_with_its_baseline_and_validates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An exported file is a valid override that records what it was written from."""
    assert main([str(tmp_path), "--export", "editorial.es"]) == 0

    written = (tmp_path / "editorial.es.md").read_text(encoding="utf-8")
    key = ProblemTemplateKey(ProblemTemplateKind.EDITORIAL, StatementLanguage.ES)
    assert written.startswith(baseline_marker(key))
    assert "ok: 1 override(s) valid" in capsys.readouterr().out


def test_export_refuses_to_clobber_without_force(tmp_path: Path) -> None:
    """An operator's edit is never overwritten by accident."""
    (tmp_path / "statement.en.md").write_text("Ours.\n", encoding="utf-8")

    assert main([str(tmp_path), "--export", "statement.en"]) == 1
    assert (tmp_path / "statement.en.md").read_text(encoding="utf-8") == "Ours.\n"
    assert main([str(tmp_path), "--export", "statement.en", "--force"]) == 0


def test_an_invalid_tree_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The same check Web and Arena run at startup."""
    (tmp_path / "statement.xx.md").write_text("x", encoding="utf-8")

    assert main([str(tmp_path)]) == 1
    assert "statement.xx.md" in capsys.readouterr().err


def test_an_unknown_export_key_fails(tmp_path: Path) -> None:
    """A typo in a key is reported rather than silently ignored."""
    assert main([str(tmp_path), "--export", "statment.en"]) == 1
