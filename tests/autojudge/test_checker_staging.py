#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The ``/data`` file set staged for an output checker."""

from __future__ import annotations

import io
import tarfile
import unicodedata

import pytest

from autojudge.checker_staging import build_checker_data_archive, checker_data_files
from autojudge.testcase_snapshot import SnapshotCase


def _case(reference: bytes | None, data: bytes = b"1 2\n") -> SnapshotCase:
    return SnapshotCase(test_case_id="tc-1", ordinal=1, input_data=data, reference_output=reference)


def _members(archive: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        return {
            member.name: tar.extractfile(member).read()  # type: ignore[union-attr]
            for member in tar.getmembers()
            if member.isfile()
        }


def test_the_checker_may_write_under_data() -> None:
    """The box user must be able to modify its copies and create temporary files (#381)."""
    with tarfile.open(fileobj=io.BytesIO(build_checker_data_archive(_case(b"r"), b"o")), mode="r") as tar:
        modes = {member.name: (member.type, member.mode) for member in tar.getmembers()}

    assert modes.pop("data") == (tarfile.DIRTYPE, 0o777)
    assert set(modes.values()) == {(tarfile.REGTYPE, 0o666)}


def test_an_absent_reference_stages_no_reference_file() -> None:
    assert checker_data_files(_case(None), b"3\n") == {"testcase.in": b"1 2\n", "contestant.out": b"3\n"}
    assert _members(build_checker_data_archive(_case(None), b"3\n")) == {
        "data/testcase.in": b"1 2\n",
        "data/contestant.out": b"3\n",
    }


def test_an_empty_reference_stages_an_empty_file() -> None:
    assert _members(build_checker_data_archive(_case(b""), b"3\n"))["data/reference.out"] == b""


@pytest.mark.parametrize(
    "reference",
    [
        unicodedata.normalize("NFC", "ação\n").encode(),
        unicodedata.normalize("NFD", "ação\n").encode(),
        b"\xef\xbb\xbfanswer",
        b"a\r\nb",
    ],
    ids=["nfc", "nfd", "bom-no-final-newline", "carriage-return"],
)
def test_the_reference_is_staged_byte_for_byte(reference: bytes) -> None:
    assert _members(build_checker_data_archive(_case(reference), b"x"))["data/reference.out"] == reference


def test_input_and_contestant_output_are_staged_even_when_empty() -> None:
    assert _members(build_checker_data_archive(_case(b"ref", data=b""), b"")) == {
        "data/testcase.in": b"",
        "data/contestant.out": b"",
        "data/reference.out": b"ref",
    }


def test_each_case_of_a_mixed_problem_stages_its_own_file_set() -> None:
    cases = [_case(None), _case(b""), _case(b"7\n")]

    staged = [sorted(checker_data_files(case, b"out")) for case in cases]

    assert staged == [
        ["contestant.out", "testcase.in"],
        ["contestant.out", "reference.out", "testcase.in"],
        ["contestant.out", "reference.out", "testcase.in"],
    ]
