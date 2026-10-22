#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Regression coverage for the concrete findings in issue 327's code review."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from shared.services.problem_package import read_problem_package
from shared.services.problem_package.constants import MAX_MEMBER_UNCOMPRESSED_BYTES
from shared.tc_zip import parse_single_testcase_zip, parse_testcases_zip
from tests.shared._testcase_archives import build_large_testcase_zip
from tests.shared.test_testcase_archive_v5 import _zip


@pytest.mark.parametrize("named", [False, True])
def test_numeric_alias_pairing_mode_is_archive_wide(tmp_path: Path, named: bool) -> None:
    """Named archives pair literal keys; numeric-only archives equate leading zeros."""
    members = {"in/01.in": b"numeric input", "out/1.out": b"numeric output"}
    if named:
        members.update({"in/sample.in": b"named input", "out/sample.out": b"named output"})
    parsed = parse_testcases_zip(_zip(members))
    expected = (b"named input", b"named output") if named else (b"numeric input", b"numeric output")
    assert parsed.pairs == {1: expected}
    warnings = [warning.message for warning in parsed.warnings]
    if named:
        assert len(warnings) == 2
        assert any("in/01.in" in warning for warning in warnings)
        assert any("out/1.out" in warning for warning in warnings)
    else:
        assert warnings == []
    path = tmp_path / "full.zip"
    path.write_bytes(_zip(members, metadata={"format_version": 5}))
    with read_problem_package(path) as staged:
        assert len(staged.package.test_cases) == 1
        assert staged.package.test_cases[0].input_path.read_bytes() == expected[0]
        assert {w.code for w in staged.package.warnings} - {"integrity_manifest_missing"} == (
            {"unmatched_testcase"} if named else set()
        )


@pytest.mark.parametrize("prefix", ["", "tests/"])
def test_relaxed_single_case_accepts_explanation_txt(prefix: str) -> None:
    """A legacy explanation filename does not select the legacy input/output branch."""
    archive = _zip({f"{prefix}case.in": b"input", f"{prefix}case.out": b"output", "explanation.txt": b"why"})
    parsed = parse_single_testcase_zip(archive)
    assert (parsed.input_bytes, parsed.output_bytes, parsed.explanation) == (b"input", b"output", "why")
    assert parsed.warnings == []


def test_relaxed_single_case_rejects_competing_explanations() -> None:
    """Two explanation representations cannot silently select one author note."""
    archive = _zip({"1.in": b"input", "1.out": b"output", "explanation.txt": b"one", "explanation/1.txt": b"two"})
    with pytest.raises(ValueError, match="competing explanations"):
        parse_single_testcase_zip(archive)


def test_relaxed_single_case_runs_archive_validation_once() -> None:
    """The fallback reuses validated member names and the same open ZIP."""
    from shared.services.problem_package.archive_safety import validate_archive

    archive = _zip({"case.in": b"input", "case.out": b"output"})
    with (
        patch("shared.tc_zip.validate_archive", wraps=validate_archive) as validate,
        patch("shared.services.problem_package.testcase_archive.validate_archive", validate),
    ):
        parsed = parse_single_testcase_zip(archive)
    assert parsed.input_bytes == b"input"
    validate.assert_called_once()


@pytest.mark.parametrize("parser", [parse_single_testcase_zip, parse_testcases_zip])
def test_bare_archive_rejects_input_just_over_64_mib(parser: object) -> None:
    """Both offline upload representations enforce the same real member ceiling."""
    archive = build_large_testcase_zip(MAX_MEMBER_UNCOMPRESSED_BYTES + 1)
    with pytest.raises(ValueError, match="per-member limit is 67108864"):
        parser(archive)  # type: ignore[operator]


def test_bare_archive_accepts_input_at_64_mib() -> None:
    """The archive limit is inclusive and separate from the inline editing gate."""
    parsed = parse_single_testcase_zip(build_large_testcase_zip(MAX_MEMBER_UNCOMPRESSED_BYTES))
    assert len(parsed.input_bytes) == MAX_MEMBER_UNCOMPRESSED_BYTES


def test_missing_samples_report_all_unknown_source_ids(tmp_path: Path) -> None:
    """Authors can repair every missing sample reference in one pass."""
    path = tmp_path / "full.zip"
    path.write_bytes(_zip({"1.in": b"x", "1.out": b"y"}, metadata={"format_version": 5, "sample_testcases": [2, 4, 9]}))
    with pytest.raises(ValueError, match=r"no test case for: \[2, 4, 9\]"), read_problem_package(path):
        pass


def test_v5_interactive_flat_inputs_ignore_directory_outputs(tmp_path: Path) -> None:
    """Ignored outputs cannot trigger mixed-layout rejection for an interactive package."""
    path = tmp_path / "interactive.zip"
    members = {"tests/001.in": b"round", "out/Named.out": b"ignored", "validator/validator.py": b"print('ready')"}
    path.write_bytes(
        _zip(
            members,
            metadata={
                "format_version": 5,
                "validator_type": "interactive",
                "custom_validator": {"language_id": "python3", "source_file": "validator/validator.py"},
            },
        )
    )
    with read_problem_package(path) as staged:
        case = staged.package.test_cases[0]
        assert case.input_path.read_bytes() == b"round"
        assert case.output_path is None
        assert not case.is_sample
        assert "ignored_interactive_output" in {w.code for w in staged.package.warnings}
