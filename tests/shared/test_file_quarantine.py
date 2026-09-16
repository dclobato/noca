#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the shared rollback-safe filesystem quarantine."""

from pathlib import Path

from shared.services.file_quarantine import FileQuarantine


def test_quarantine_restore_puts_directory_back(tmp_path: Path) -> None:
    source = tmp_path / "problem-id"
    source.mkdir()
    testcase = source / "001.in"
    testcase.write_text("input\n")
    quarantine_directory = tmp_path / ".quarantine"
    quarantine = FileQuarantine()

    quarantine.move(source, quarantine_directory)
    assert not source.exists()

    quarantine.restore()
    assert testcase.read_text() == "input\n"
    assert not quarantine_directory.exists()


def test_quarantine_discard_removes_committed_artifacts(tmp_path: Path) -> None:
    source = tmp_path / "problem-id"
    source.mkdir()
    (source / "001.in").write_text("input\n")
    quarantine_directory = tmp_path / ".quarantine"
    quarantine = FileQuarantine()

    quarantine.move(source, quarantine_directory)
    quarantine.discard()

    assert not source.exists()
    assert not quarantine_directory.exists()
