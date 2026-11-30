#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The job-local snapshot's file reader, without a database."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

import autojudge.testcase_snapshot as snapshot_module
from autojudge.testcase_snapshot import (
    SnapshotRow,
    TestCaseDataError,
    read_snapshot_files,
)
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy

REQUIRED = TestCaseOutputPolicy.REQUIRED
IGNORED = TestCaseOutputPolicy.IGNORED
OPTIONAL = TestCaseOutputPolicy.OPTIONAL
PROBLEM = "problem-1"


def _write(root: Path, ordinal: int, data: bytes, reference: bytes | None = None, problem_id: str = PROBLEM) -> None:
    base = root / problem_id
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{ordinal:03d}.in").write_bytes(data)
    if reference is not None:
        (base / f"{ordinal:03d}.out").write_bytes(reference)


def _row(ordinal: int, size: int | None = None) -> SnapshotRow:
    return SnapshotRow(test_case_id=f"tc-{ordinal}", ordinal=ordinal, output_size_bytes=size)


def _write_checker(root: Path, ordinal: int, data: bytes, reference: bytes | None = None) -> None:
    _write(root, ordinal, data, b"public example")
    if reference is not None:
        (root / PROBLEM / f"{ordinal:03d}.ref").write_bytes(reference)


def _checker_row(ordinal: int, size: int | None = None) -> SnapshotRow:
    return SnapshotRow(f"tc-{ordinal}", ordinal, len(b"public example"), reference_size_bytes=size)


# ---------------------------------------------------------------------------
# Rows are the authority
# ---------------------------------------------------------------------------


def test_cases_follow_the_row_ordinals_including_gaps(tmp_path: Path) -> None:
    for ordinal in (1, 3):
        _write(tmp_path, ordinal, f"{ordinal}\n".encode(), f"o{ordinal}\n".encode())

    cases = read_snapshot_files(PROBLEM, tmp_path, [_row(1), _row(3)], REQUIRED)

    assert [(case.test_case_id, case.ordinal, case.input_data) for case in cases] == [
        ("tc-1", 1, b"1\n"),
        ("tc-3", 3, b"3\n"),
    ]


def test_stray_files_without_a_row_are_ignored(tmp_path: Path) -> None:
    _write(tmp_path, 1, b"1\n", b"1\n")
    _write(tmp_path, 2, b"stray\n", b"stray\n")

    cases = read_snapshot_files(PROBLEM, tmp_path, [_row(1)], REQUIRED)

    assert [case.ordinal for case in cases] == [1]


@pytest.mark.parametrize(
    ("setup", "rows", "message"),
    [
        (lambda root: None, [_row(1)], "directory not found"),
        (lambda root: (root / PROBLEM).mkdir(), [], "no test cases"),
        (lambda root: _write(root, 2, b"x"), [_row(1)], "Input file of test case 001"),
    ],
    ids=["missing-directory", "no-rows", "missing-input"],
)
def test_missing_authoritative_data_raises(tmp_path: Path, setup, rows, message: str) -> None:
    setup(tmp_path)
    with pytest.raises(TestCaseDataError, match=message):
        read_snapshot_files(PROBLEM, tmp_path, rows, REQUIRED)


# ---------------------------------------------------------------------------
# Required policy (standard): unchanged normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_input", "raw_output", "expected"),
    [
        (b"P\r\n", b"YES\r\n", (b"P\n", b"YES\n")),
        (b"P\r", b"YES\r", (b"P\n", b"YES\n")),
        (b"a\r\n\r\nb\r\n", b"x\r\n\r\ny\r\n", (b"a\n\nb\n", b"x\n\ny\n")),
        (b"P\n", b"YES\n", (b"P\n", b"YES\n")),
    ],
    ids=["crlf", "lone-cr", "empty-line", "already-lf"],
)
def test_required_outputs_are_normalized(
    tmp_path: Path, raw_input: bytes, raw_output: bytes, expected: tuple[bytes, bytes]
) -> None:
    _write(tmp_path, 1, raw_input, raw_output)

    [case] = read_snapshot_files(PROBLEM, tmp_path, [_row(1)], REQUIRED)

    assert (case.input_data, case.expected_output) == expected


def test_required_output_must_exist(tmp_path: Path) -> None:
    _write(tmp_path, 1, b"1\n")

    with pytest.raises(TestCaseDataError, match="Missing expected output"):
        read_snapshot_files(PROBLEM, tmp_path, [_row(1)], REQUIRED)


# ---------------------------------------------------------------------------
# Ignored policy (interactive)
# ---------------------------------------------------------------------------


def test_ignored_outputs_are_never_read(tmp_path: Path) -> None:
    _write(tmp_path, 1, b"seed\r\n", b"leftover\n")

    [case] = read_snapshot_files(PROBLEM, tmp_path, [_row(1, 9)], IGNORED)

    assert (case.input_data, case.reference_output) == (b"seed\n", None)
    with pytest.raises(TestCaseDataError, match="no expected output"):
        _ = case.expected_output


# ---------------------------------------------------------------------------
# Optional policy (checker): opaque reference bytes
# ---------------------------------------------------------------------------

_NFC = unicodedata.normalize("NFC", "ação\n").encode()
_NFD = unicodedata.normalize("NFD", "ação\n").encode()
_BOM = b"\xef\xbb\xbfanswer\n"
_NO_FINAL_NEWLINE = b"answer"


@pytest.mark.parametrize(
    "reference",
    [b"", _NFC, _NFD, _BOM, _NO_FINAL_NEWLINE, b"a\r\nb\r"],
    ids=["empty", "nfc", "nfd", "bom", "no-final-newline", "carriage-returns"],
)
def test_optional_references_are_kept_byte_for_byte(tmp_path: Path, reference: bytes) -> None:
    _write_checker(tmp_path, 1, b"1\n", reference)

    [case] = read_snapshot_files(PROBLEM, tmp_path, [_checker_row(1, len(reference))], OPTIONAL)

    assert case.reference_output == reference


def test_optional_reference_absent_and_empty_stay_distinct(tmp_path: Path) -> None:
    _write_checker(tmp_path, 1, b"1\n")
    _write_checker(tmp_path, 2, b"2\n", b"")
    _write_checker(tmp_path, 3, b"3\n", b"ref\n")

    cases = read_snapshot_files(PROBLEM, tmp_path, [_checker_row(1), _checker_row(2, 0), _checker_row(3, 4)], OPTIONAL)

    assert [case.reference_output for case in cases] == [None, b"", b"ref\n"]


@pytest.mark.parametrize(
    ("reference", "size", "message"),
    [
        (b"ref\n", None, "row says it does not have"),
        (None, 4, "is missing"),
        (b"ref\n", 5, "holds 4 bytes"),
    ],
    ids=["file-without-size", "size-without-file", "size-mismatch"],
)
def test_optional_reference_must_match_its_checker_row(
    tmp_path: Path, reference: bytes | None, size: int | None, message: str
) -> None:
    _write_checker(tmp_path, 1, b"1\n", reference)

    with pytest.raises(TestCaseDataError, match=message):
        read_snapshot_files(PROBLEM, tmp_path, [_checker_row(1, size)], OPTIONAL)


def test_optional_reference_over_the_cap_raises_instead_of_truncating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot_module, "TEST_FILE_MAX_BYTES", 4)
    _write_checker(tmp_path, 1, b"1\n", b"12345")

    with pytest.raises(TestCaseDataError, match="exceeds 4 bytes"):
        read_snapshot_files(PROBLEM, tmp_path, [_checker_row(1, 5)], OPTIONAL)
