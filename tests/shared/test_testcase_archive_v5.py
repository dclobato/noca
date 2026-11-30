#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""V5 archive acceptance, metadata associations, safety, and legacy isolation."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from pathlib import Path

import pytest

from shared.services.problem_package import PackageError, build_package, read_problem_package
from shared.services.problem_package.constants import FORMAT_VERSION
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy
from shared.tc_zip import parse_single_testcase_zip, parse_testcases_zip


def _zip(members: dict[str, bytes], *, metadata: dict[str, object] | None = None) -> bytes:
    """Build an archive, optionally including a full-package declaration."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        if metadata is not None:
            archive.writestr("statement.md", "# Example\n")
            archive.writestr("problem.json", json.dumps({"title": "Example", "validator_type": "standard", **metadata}))
    return buffer.getvalue()


@pytest.mark.parametrize("input_dir", ["in", "INPUT"])
@pytest.mark.parametrize("output_dir", ["out", "OUTPUT", "sol", "SOLUTION"])
@pytest.mark.parametrize(
    "input_name,output_name", [("A.in", "a.sol"), ("A.in", "a.ans"), ("data.txt", "DATA.TXT"), ("teste1", "teste1")]
)
def test_directory_aliases_and_names(
    tmp_path: Path, input_dir: str, output_dir: str, input_name: str, output_name: str
) -> None:
    """Every alias supports stripped stream suffixes and literal other names."""
    parsed = parse_testcases_zip(_zip({f"{input_dir}/{input_name}": b"a\r\n", f"{output_dir}/{output_name}": b""}))
    assert parsed.pairs == {1: (b"a\n", b"")}
    path = tmp_path / "full.zip"
    path.write_bytes(
        _zip(
            {f"{input_dir}/{input_name}": b"a\r\n", f"{output_dir}/{output_name}": b""}, metadata={"format_version": 5}
        )
    )
    with read_problem_package(path) as staged:
        assert staged.package.test_cases[0].input_path.read_bytes() == b"a\n"
        assert staged.package.test_cases[0].output_path.read_bytes() == b""


@pytest.mark.parametrize("prefix", ["", "test/", "TESTS/"])
@pytest.mark.parametrize("extension", ["sol", "ans", "ANS"])
def test_flat_locations(prefix: str, extension: str) -> None:
    """Root layouts remain supported alongside the new flat directories."""
    assert parse_testcases_zip(_zip({f"{prefix}Example.in": b"x", f"{prefix}example.{extension}": b"y"})).pairs == {
        1: (b"x", b"y")
    }


def test_ans_pairs_numeric_solution_directory_and_conflicts_with_other_output_extensions() -> None:
    """``solution/001.ans`` pairs with ``in/001.in``; two output extensions for one key stay ambiguous."""
    assert parse_testcases_zip(_zip({"in/001.in": b"x", "solution/001.ans": b"y"})).pairs == {1: (b"x", b"y")}
    with pytest.raises(ValueError, match="001"):
        parse_testcases_zip(_zip({"in/001.in": b"x", "out/001.out": b"y", "solution/001.ans": b"z"}))


def test_order_is_numeric_first_then_alphabetical_and_independent_of_zip_order() -> None:
    """Named digit runs stay lexical; mixed numeric aliases stay distinct."""
    keys = ["teste2", "10", "teste10", "1", "001", "2", "teste1", "A"]
    members = {f"{side}/{key}.{ext}": key.encode() for key in keys for side, ext in [("in", "in"), ("out", "out")]}
    expected = [b"001", b"1", b"2", b"10", b"A", b"teste1", b"teste10", b"teste2"]
    for ordered in (members, dict(reversed(list(members.items())))):
        assert [pair[0] for pair in parse_testcases_zip(_zip(ordered)).pairs.values()] == expected


def test_unicode_pairing_and_numeric_only_equivalence() -> None:
    """NFC and casefold pair names; numeric-only keys retain leading-zero equivalence."""
    assert parse_testcases_zip(_zip({"in/É.in": b"x", "out/e\u0301.out": b"y"})).pairs == {1: (b"x", b"y")}
    assert parse_testcases_zip(_zip({"0002.in": b"x", "2.out": b"y"})).pairs == {1: (b"x", b"y")}


@pytest.mark.parametrize(
    "aliases",
    [
        {"A.out": b"a", "A.sol": b"b"},
        {"tests/A.in": b"a", "A.in": b"b"},
        {"in/A.in": b"a", "input/a": b"b"},
        {"1.in": b"a", "001.in": b"b"},
    ],
)
def test_ambiguous_candidates_fail(aliases: dict[str, bytes]) -> None:
    """No ambiguous stream can be selected even if other usable cases exist."""
    with pytest.raises(ValueError, match="both provide"):
        parse_testcases_zip(_zip(aliases))


def test_unmatched_files_warn_and_single_case_accepts_one_usable_pair() -> None:
    """Unmatched and misplaced members do not turn one usable pair into two cases."""
    archive = _zip({"tests/A.in": b"a", "tests/A.out": b"b", "tests/B.in": b"unused", "wrapper/C.in": b"unused"})
    parsed = parse_testcases_zip(archive)
    assert {w.code for w in parsed.warnings} == {"unmatched_testcase", "unrecognized_member"}
    single = parse_single_testcase_zip(archive)
    assert (single.input_bytes, single.output_bytes) == (b"a", b"b")
    assert single.warnings == parsed.warnings


@pytest.mark.parametrize(
    "members,match",
    [
        ({"test/A.in": b"a", "test/A.out": b"b", "tests/B.in": b"c", "tests/B.sol": b"d"}, "exactly one"),
        ({"input.txt": b"a", "output.txt": b"b", "A.in": b"c"}, "competing"),
        ({"input.txt": b"a", "other/INPUT.TXT": b"b", "output.txt": b"c"}, "both provide"),
        ({"tests/A.in": b"a", "out/A.out": b"b"}, "mixes flat"),
        ({"A.in": b"a", "B.out": b"b"}, "No valid"),
    ],
)
def test_single_case_failures(members: dict[str, bytes], match: str) -> None:
    """Cardinality, representation collisions, and missing pairs are hard errors."""
    with pytest.raises(ValueError, match=match):
        parse_single_testcase_zip(_zip(members))


def test_interactive_ignored_outputs_cannot_change_numeric_mode_or_layout() -> None:
    """Ignored named/duplicate outputs cannot split numeric identities or mix layouts."""
    archive = _zip({"in/001.in": b"a", "named.out": b"b", "named.sol": b"c"})
    parsed = parse_testcases_zip(archive, output_policy=TestCaseOutputPolicy.IGNORED)
    assert parsed.pairs == {1: (b"a", None)}
    assert "ignored_interactive_output" in {w.code for w in parsed.warnings}
    with pytest.raises(ValueError, match="both provide"):
        parse_testcases_zip(
            _zip({"in/001.in": b"a", "input/1": b"b", "named.out": b"c"}), output_policy=TestCaseOutputPolicy.IGNORED
        )


@pytest.mark.parametrize("parser", [parse_testcases_zip, parse_single_testcase_zip])
@pytest.mark.parametrize("unsafe", ["../ignored", "/absolute", "x\\y", "x//y", "__MACOSX/../escape"])
def test_unsafe_unrecognized_members_are_rejected(parser: object, unsafe: str) -> None:
    """Unmatched or junk members cannot bypass archive path validation."""
    with pytest.raises(ValueError):
        parser(_zip({"A.in": b"a", "A.out": b"b", unsafe: b"ignored"}))  # type: ignore[operator]


def test_duplicate_zip_members_and_symlinks_fail() -> None:
    """Bare imports enforce the same duplicate and symlink protections as packages."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("A.in", b"a")
        with pytest.warns(UserWarning):
            archive.writestr("A.in", b"b")
        archive.writestr("A.out", b"c")
    with pytest.raises(ValueError, match="duplicate member"):
        parse_testcases_zip(buffer.getvalue())
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("ignored")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "target")
    with pytest.raises(ValueError, match="symbolic link"):
        parse_testcases_zip(buffer.getvalue())


@pytest.mark.parametrize("count", [1000, 1001])
def test_limit_counts_retained_cases_and_not_source_values(count: int) -> None:
    """Large source identifiers and unmatched members do not consume case slots."""
    members = {f"{key}.{ext}": b"" for key in range(5000, 5000 + count) for ext in ("in", "out")}
    members["unmatched.in"] = b""
    if count == 1001:
        with pytest.raises(ValueError, match="Too many test cases"):
            parse_testcases_zip(_zip(members))
    else:
        assert len(parse_testcases_zip(_zip(members)).pairs) == count


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
def test_versioned_metadata_associations_and_export_roundtrip(tmp_path: Path, version: int) -> None:
    """Legacy and v5 sample/explanation source associations survive canonical exports."""
    members = {f"in/{key}.in": str(key).encode() for key in [10, 2]}
    members.update({f"out/{key}.out": str(key).encode() for key in [10, 2]})
    members["explanation/010.txt"] = b"why ten"
    if version == 5:
        members.update({"input/A": b"named", "output/A": b"named output"})
    path = tmp_path / "source.zip"
    path.write_bytes(_zip(members, metadata={"format_version": version, "sample_testcases": [10]}))
    with read_problem_package(path) as staged:
        cases = staged.package.test_cases
        assert [c.input_path.read_bytes() for c in cases][:2] == [b"2", b"10"]
        assert [(c.ordinal, c.explanation) for c in cases if c.is_sample] == [(2, "why ten")]
        exported = build_package(staged.package, tmp_path / "exported.zip", profile="full")
        with zipfile.ZipFile(exported) as archive:
            assert {"in/0001.in", "out/0001.out", "explanation/0002.txt"} <= set(archive.namelist())
            assert json.loads(archive.read("problem.json"))["format_version"] == FORMAT_VERSION
        with read_problem_package(exported) as imported:
            assert [(c.is_sample, c.explanation) for c in imported.package.test_cases] == [
                (c.is_sample, c.explanation) for c in cases
            ]


@pytest.mark.parametrize(
    "members,samples,error",
    [
        ({"A.in": b"a", "A.out": b"b"}, [1], "no test case"),
        ({"1.in": b"a", "1.out": b"b", "001.in": b"c", "001.out": b"d", "A.in": b"e", "A.out": b"f"}, [1], "ambiguous"),
        ({"A.in": b"a", "A.out": b"b", "2.in": b"unmatched"}, [2], "no test case"),
    ],
)
def test_invalid_samples_fail_before_import(
    tmp_path: Path, members: dict[str, bytes], samples: list[int], error: str
) -> None:
    """Samples must resolve to exactly one retained numeric source identity."""
    path = tmp_path / "source.zip"
    path.write_bytes(_zip(members, metadata={"format_version": 5, "sample_testcases": samples}))
    with pytest.raises(ValueError, match=error), read_problem_package(path):
        pass


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_legacy_packages_do_not_enable_relaxed_naming(tmp_path: Path, version: int) -> None:
    """A newer implementation does not reinterpret an older declaration."""
    path = tmp_path / "old.zip"
    path.write_bytes(_zip({"input/A": b"a", "solution/A": b"b"}, metadata={"format_version": version}))
    with pytest.raises(ValueError, match="No valid"), read_problem_package(path):
        pass


def test_large_source_metadata_and_original_hash_manifest(tmp_path: Path) -> None:
    """A numeric source above 1000 retains sample metadata and hashes raw bytes."""
    members = {"input/5000.in": b"x\r\n", "solution/5000.sol": b"y\r", "explanation/5000.txt": b"why"}
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in members.items()}
    digests["statement.md"] = hashlib.sha256(b"# Example\n").hexdigest()
    path = tmp_path / "full.zip"
    path.write_bytes(_zip(members, metadata={"format_version": 5, "sample_testcases": [5000], "sha256": digests}))
    with read_problem_package(path) as staged:
        case = staged.package.test_cases[0]
        assert (case.ordinal, case.is_sample, case.explanation) == (1, True, "why")
        assert case.input_path.read_bytes() == b"x\n"
        assert case.output_path.read_bytes() == b"y\n"
        assert not staged.package.warnings


def test_interactive_full_package_uses_input_only_mode(tmp_path: Path) -> None:
    """Ignored named output aliases cannot make numeric input identities literal."""
    members = {
        "input/001": b"x",
        "named.out": b"ignored",
        "named.sol": b"ignored",
        "explanation/1.txt": b"why",
        "validator/validator.py": b"print('ready')",
    }
    path = tmp_path / "interactive.zip"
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
        assert case.input_path.read_bytes() == b"x"
        assert case.output_path is None
        assert not case.is_sample
        assert case.explanation == "why"
        assert "ignored_interactive_output" in {w.code for w in staged.package.warnings}


def test_named_legacy_single_filenames_in_alias_directories() -> None:
    """A directory case literally named input.txt is not mistaken for legacy files."""
    single = parse_single_testcase_zip(_zip({"input/input.txt": b"x", "output/input.txt": b"y"}))
    assert (single.input_bytes, single.output_bytes) == (b"x", b"y")


def test_numeric_source_names_do_not_depend_on_python_integer_digit_limits() -> None:
    """Arbitrary numeric identifiers sort and pair without conversion limits."""
    key = "9" * 5000
    parsed = parse_testcases_zip(_zip({f"{key}.in": b"x", f"{key}.out": b"y"}))
    assert parsed.pairs == {1: (b"x", b"y")}


def test_ans_is_not_recognized_by_legacy_versions(tmp_path: Path) -> None:
    """Versions 1-4 keep ``.out``/``.sol``; an ``.ans`` output is left unmatched."""
    path = tmp_path / "v4.zip"
    path.write_bytes(_zip({"in/001.in": b"a", "out/001.ans": b"b"}, metadata={"format_version": 4}))
    with pytest.raises(PackageError), read_problem_package(path):
        pass
