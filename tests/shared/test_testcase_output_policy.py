#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Strategy-aware ``.out`` rules: required, ignored, or optional per case.

The optional (checker) path is exercised on all three parsers -- bulk ZIP, single
case, and the package reader -- because each validates its bytes separately.
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest

from shared.enumerations import ProblemValidatorType
from shared.services.problem_package import PackageError, read_problem_package
from shared.services.problem_package.errors import WARN_IGNORED_INTERACTIVE_OUTPUT, WARN_UNMATCHED_TESTCASE
from shared.services.problem_package.preflight import scan_archive
from shared.services.problem_package.testcase_archive import index_testcase_members
from shared.services.problem_package.testcase_output_policy import (
    TestCaseOutputPolicy,
    output_policy_for,
    packaged_output_path,
    ships_output,
)
from shared.tc_zip import parse_single_testcase_zip, parse_testcases_zip

OPTIONAL = TestCaseOutputPolicy.OPTIONAL

# (raw .out bytes, canonical stored bytes): only CRLF and lone CR change.
BYTE_MATRIX = [
    pytest.param(b"a\r\nb\r\n", b"a\nb\n", id="crlf"),
    pytest.param(b"a\rb\r", b"a\nb\n", id="lone-cr"),
    pytest.param(b"a\r\r\nb", b"a\n\nb", id="cr-then-crlf"),
    pytest.param(b"a\nb\n", b"a\nb\n", id="lf-unchanged"),
    pytest.param(b"42", b"42", id="no-final-newline-kept"),
    pytest.param(b"  x \t\n\n", b"  x \t\n\n", id="whitespace-kept"),
    pytest.param("olá \U0001f30d\n".encode(), "olá \U0001f30d\n".encode(), id="unicode-nfc"),
    pytest.param("café\n".encode(), "café\n".encode(), id="unicode-nfd-not-recomposed"),
    pytest.param("﻿bom\n".encode(), "﻿bom\n".encode(), id="bom-kept"),
    pytest.param(b"", b"", id="empty"),
]
INVALID_UTF8 = [pytest.param(b"\xff\xfe", id="binary"), pytest.param(b"ok\xc3", id="truncated-sequence")]


def _zip(members: dict[str, bytes]) -> bytes:
    """Build a ZIP holding exactly ``members``."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _checker_package_cases(tmp_path: Path, members: dict[str, bytes]) -> list[tuple[bytes, bytes | None]]:
    """Read input and private reference pairs from the real v6 importer."""
    with read_problem_package(_checker_package(tmp_path, members), staging_parent=tmp_path) as staged:
        return [
            (case.input_path.read_bytes(), None if case.reference_path is None else case.reference_path.read_bytes())
            for case in staged.package.test_cases
        ]


@pytest.mark.parametrize(
    "strategy,policy",
    [
        (ProblemValidatorType.STANDARD, TestCaseOutputPolicy.REQUIRED),
        (ProblemValidatorType.INTERACTIVE, TestCaseOutputPolicy.IGNORED),
        (ProblemValidatorType.OUTPUT_CHECKER, TestCaseOutputPolicy.OPTIONAL),
    ],
)
def test_each_strategy_has_one_output_policy(strategy: ProblemValidatorType, policy: TestCaseOutputPolicy) -> None:
    assert output_policy_for(strategy) is policy


@pytest.mark.parametrize("is_sample", [True, False])
@pytest.mark.parametrize("policy", list(TestCaseOutputPolicy))
def test_output_projection_is_sample_aware(tmp_path: Path, policy: TestCaseOutputPolicy, is_sample: bool) -> None:
    ships = policy is TestCaseOutputPolicy.REQUIRED or (policy is OPTIONAL and is_sample)
    path = tmp_path / "case.out"
    assert ships_output(policy, is_sample=is_sample) is ships
    assert packaged_output_path(policy, path, is_sample=is_sample) == (path if ships else None)


@pytest.mark.parametrize("inputs", [("in/1.in", "in/2.in", "in/3.in"), ("1.in", "2.in", "3.in")])
def test_references_keep_mixed_presence_absent_and_empty(tmp_path: Path, inputs: tuple[str, str, str]) -> None:
    members = dict(zip(inputs, (b"a", b"b", b"c"), strict=True))
    members.update({"reference/1.ref": b"x", "reference/3.ref": b""})
    parsed = parse_testcases_zip(_zip(members), output_policy=OPTIONAL)
    assert parsed.pairs == {1: (b"a", None), 2: (b"b", None), 3: (b"c", None)}
    assert parsed.references == {1: b"x", 3: b""}
    assert _checker_package_cases(tmp_path, members) == [(b"a", b"x"), (b"b", None), (b"c", b"")]


def test_an_optional_output_without_its_input_is_refused_by_name(tmp_path: Path) -> None:
    members = {"in/1.in": b"a", "out/1.out": b"x", "out/9.out": b"y", "out/2.out": b"z"}
    with pytest.raises(ValueError, match=r"'out/2\.out', 'out/9\.out'"):
        parse_testcases_zip(_zip(members), output_policy=OPTIONAL)
    with pytest.raises(PackageError, match=r"'out/2\.out', 'out/9\.out'"):
        _checker_package_cases(tmp_path, members)


def test_optional_outputs_count_toward_the_mixed_layout_check() -> None:
    archive = _zip({"in/1.in": b"a", "1.out": b"x"})
    with pytest.raises(ValueError, match="mixes flat and directory"):
        parse_testcases_zip(archive, output_policy=OPTIONAL)
    # An ignored output takes no part in it, exactly as before.
    assert parse_testcases_zip(archive, output_policy=TestCaseOutputPolicy.IGNORED).pairs == {1: (b"a", None)}


def test_a_required_output_still_warns_and_drops_unmatched_cases() -> None:
    parsed = parse_testcases_zip(_zip({"in/1.in": b"a", "out/1.out": b"x", "in/2.in": b"b", "out/3.out": b"c"}))
    assert parsed.pairs == {1: (b"a", b"x")}
    assert [warning.code for warning in parsed.warnings].count(WARN_UNMATCHED_TESTCASE) == 2


def test_an_ignored_output_is_still_dropped_with_a_warning() -> None:
    parsed = parse_testcases_zip(
        _zip({"in/1.in": b"a", "out/1.out": b"x", "out/2.out": b"y"}), output_policy=TestCaseOutputPolicy.IGNORED
    )
    assert parsed.pairs == {1: (b"a", None)}
    assert WARN_IGNORED_INTERACTIVE_OUTPUT in [warning.code for warning in parsed.warnings]


def test_a_legacy_interactive_package_still_checks_outputs_for_mixed_layouts() -> None:
    with pytest.raises(ValueError, match="mixes flat and directory"):
        index_testcase_members(["in/001.in", "001.out"], format_version=4, output_policy=TestCaseOutputPolicy.IGNORED)


# Each parser below reads a checker case whose .out holds ``raw``; all must agree.
_OptionalReader = Callable[[Path, bytes], bytes | None]


def _read_bulk(_tmp: Path, raw: bytes) -> bytes | None:
    return parse_testcases_zip(_zip({"in/1.in": b"i", "reference/1.ref": raw}), output_policy=OPTIONAL).references[1]


def _read_single_relaxed(_tmp: Path, raw: bytes) -> bytes | None:
    return parse_single_testcase_zip(
        _zip({"in/1.in": b"i", "reference/1.ref": raw}), output_policy=OPTIONAL
    ).reference_bytes


def _read_package(tmp: Path, raw: bytes) -> bytes | None:
    return _checker_package_cases(tmp, {"in/1.in": b"i", "reference/1.ref": raw})[0][1]


READERS = [
    pytest.param(_read_bulk, id="bulk"),
    pytest.param(_read_single_relaxed, id="single-relaxed"),
    pytest.param(_read_package, id="package"),
]


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("raw,canonical", BYTE_MATRIX)
def test_every_parser_normalizes_only_line_endings(
    tmp_path: Path, reader: _OptionalReader, raw: bytes, canonical: bytes
) -> None:
    assert reader(tmp_path, raw) == canonical


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("raw", INVALID_UTF8)
def test_every_parser_refuses_an_output_that_is_not_utf8(tmp_path: Path, reader: _OptionalReader, raw: bytes) -> None:
    with pytest.raises(ValueError, match="UTF-8"):  # PackageError is a ValueError
        reader(tmp_path, raw)


def test_a_single_case_without_output_has_no_reference() -> None:
    assert parse_single_testcase_zip(_zip({"input.txt": b"i"}), output_policy=OPTIONAL).output_bytes is None
    assert parse_single_testcase_zip(_zip({"in/1.in": b"i"}), output_policy=OPTIONAL).output_bytes is None


def test_a_single_case_needs_its_input_even_when_the_output_is_optional() -> None:
    with pytest.raises(ValueError, match="must contain input.txt"):
        parse_single_testcase_zip(_zip({"output.txt": b"x"}), output_policy=OPTIONAL)
    with pytest.raises(ValueError, match="without matching input"):
        parse_single_testcase_zip(_zip({"in/1.in": b"i", "out/1.out": b"x", "out/2.out": b"y"}), output_policy=OPTIONAL)


def test_a_single_case_keeps_the_required_and_ignored_rules() -> None:
    with pytest.raises(ValueError, match="must contain output.txt"):
        parse_single_testcase_zip(_zip({"input.txt": b"i"}))
    single = parse_single_testcase_zip(
        _zip({"input.txt": b"i", "output.txt": b"x"}), output_policy=TestCaseOutputPolicy.IGNORED
    )
    assert single.output_bytes is None
    assert WARN_IGNORED_INTERACTIVE_OUTPUT in [warning.code for warning in single.warnings]


def _checker_package(tmp_path: Path, members: dict[str, bytes]) -> Path:
    """Write a genuine version-6 checker package around ``members``."""
    path = tmp_path / "package.zip"
    metadata = {
        "title": "Example",
        "format_version": 6,
        "validator_type": "checker",
        "custom_validator": {"language_id": "python3", "source_file": "validator/validator.py"},
    }
    path.write_bytes(
        _zip(
            {
                **members,
                "statement.md": b"# Example\n",
                "validator/validator.py": b"raise SystemExit(0)\n",
                "problem.json": json.dumps(metadata).encode(),
            }
        )
    )
    return path


def test_preflight_does_not_treat_checker_outputs_as_ignored(tmp_path: Path) -> None:
    # An ignored output would skip the layout check; a checker reference must not.
    path = _checker_package(tmp_path, {"in/1.in": b"a", "1.out": b"x"})
    with zipfile.ZipFile(path) as archive, pytest.raises(PackageError, match="mixes flat and directory"):
        scan_archive(archive)


def test_a_checker_package_reads_end_to_end_with_optional_references(tmp_path: Path) -> None:
    members = {"in/1.in": b"a", "reference/1.ref": b"x\r\n", "in/2.in": b"b", "in/3.in": b"c", "reference/3.ref": b""}
    with read_problem_package(_checker_package(tmp_path, members), staging_parent=tmp_path) as staged:
        assert staged.package.metadata.validator_type is ProblemValidatorType.OUTPUT_CHECKER
        outputs = [
            None if case.reference_path is None else case.reference_path.read_bytes()
            for case in staged.package.test_cases
        ]
    assert outputs == [b"x\n", None, b""]


def test_a_checker_package_with_an_orphan_reference_is_refused(tmp_path: Path) -> None:
    path = _checker_package(tmp_path, {"in/1.in": b"a", "reference/1.ref": b"x", "reference/2.ref": b"y"})
    with pytest.raises(PackageError, match=r"'reference/2\.ref'"), read_problem_package(path, staging_parent=tmp_path):
        pass
