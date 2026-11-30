#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Storage and export of optional checker reference outputs.

Absent and empty are different states: absent is no file and a ``None`` size,
empty is a zero-byte file and size ``0``. Writes, size reads, and package exports
must all keep them apart.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.services.problem_package import build_package, read_problem_package
from shared.services.problem_package.model import ProblemPackage
from shared.services.testcase_files import read_testcase_sizes, write_testcase_files_into
from tests.shared._checker_package import checker_package_bytes


def test_writing_none_removes_the_output_and_empty_keeps_a_zero_byte_file(tmp_path: Path) -> None:
    assert write_testcase_files_into(tmp_path, 1, b"in\r\n", b"out\r\n") == (3, 4)
    assert write_testcase_files_into(tmp_path, 1, b"in\n", None) == (3, None)
    assert not (tmp_path / "001.out").exists()
    assert write_testcase_files_into(tmp_path, 2, b"in\n", b"") == (3, 0)
    assert (tmp_path / "002.out").read_bytes() == b""


def test_size_reads_tell_an_absent_output_from_an_empty_one(tmp_path: Path) -> None:
    problem_id = "11111111-1111-1111-1111-111111111111"
    base = tmp_path / problem_id
    base.mkdir()
    write_testcase_files_into(base, 1, b"abc\n", None)
    write_testcase_files_into(base, 2, b"abc\n", b"")
    write_testcase_files_into(base, 3, b"abc\n", b"x\n")

    assert read_testcase_sizes(problem_id, 1, tmp_path) == (4, None)
    assert read_testcase_sizes(problem_id, 2, tmp_path) == (4, 0)
    assert read_testcase_sizes(problem_id, 3, tmp_path) == (4, 2)


@pytest.fixture
def checker_package(tmp_path: Path) -> Iterator[ProblemPackage]:
    """Hold the staging context open while testing an exported checker package."""
    source = tmp_path / "source.zip"
    source.write_bytes(checker_package_bytes())
    with read_problem_package(source, staging_parent=tmp_path) as staged:
        yield staged.package


def test_a_full_package_ships_every_present_reference_with_its_digest(
    tmp_path: Path, checker_package: ProblemPackage
) -> None:
    destination = build_package(checker_package, tmp_path / "full.zip", profile="full", require_importable=False)
    with zipfile.ZipFile(destination) as archive:
        names = set(archive.namelist())
        digests = json.loads(archive.read("problem.json"))["sha256"]
        assert {"out/0001.out", "reference/0001.ref", "reference/0003.ref"} <= names
        assert "out/0002.out" not in names
        assert archive.read("out/0001.out") == b"3\n"
        assert archive.read("reference/0001.ref") == b"7\n"
        assert archive.read("reference/0003.ref") == b""
    assert digests["reference/0001.ref"] == hashlib.sha256(b"7\n").hexdigest()
    assert digests["reference/0003.ref"] == hashlib.sha256(b"").hexdigest()
    assert "out/0002.out" not in digests


def test_a_public_package_ships_only_the_public_sample_files(tmp_path: Path, checker_package: ProblemPackage) -> None:
    destination = build_package(checker_package, tmp_path / "public.zip", profile="public")
    with zipfile.ZipFile(destination) as archive:
        names = set(archive.namelist())
    assert names == {"statement.md", "in/0001.in", "out/0001.out"}
