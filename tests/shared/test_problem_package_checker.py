#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Package format version 6: the ``checker`` strategy (issue #383).

Reading, refusals before persistence, manifest verification, writing, the public profile, and the
read-write-read round trip. Older versions keep their own modules.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from shared.enumerations import ProblemValidatorType
from shared.services.problem_package import PackageError, build_package, read_problem_package
from shared.services.problem_package.constants import (
    FORMAT_VERSION,
    OUTPUT_CHECKER_FORMAT_VERSION,
    SUPPORTED_FORMAT_VERSIONS,
)
from shared.services.problem_package.errors import (
    WARN_IGNORED_INTERACTIVE_OUTPUT,
    WARN_IGNORED_VALIDATOR_MEMBER,
    WARN_INTEGRITY_MANIFEST_MISSING,
)
from shared.services.problem_package.metadata_strategy import written_format_version
from tests.shared.test_problem_package import MINIMAL_STATEMENT, read, write_zip

SOURCE_MEMBER = "validator/validator.py"
SOURCE = "import sys\nsys.exit(0)\n"
VALIDATOR_SPEC = {"language_id": "python3", "source_file": SOURCE_MEMBER}


def checker_members(**extra: bytes | str) -> dict[str, bytes | str]:
    """Members of a checker package whose cases mix absent and present references."""
    return {
        "statement.md": MINIMAL_STATEMENT,
        "in/0001.in": "1\n",
        "out/0001.out": "Public sample 1\n",
        "reference/0001.ref": "um\r\ndois\r\n",
        "in/0002.in": "2\n",
        "out/0002.out": "Public sample 2\n",
        "in/0003.in": "3\n",
        "reference/0003.ref": "",
        "in/0004.in": "4\n",
        "reference/0004.ref": "ação ✓\n",
        SOURCE_MEMBER: SOURCE,
        **extra,
    }


def checker_metadata(**overrides: Any) -> dict[str, Any]:
    """Return version-6 checker metadata."""
    return {
        "title": "Checker",
        "format_version": 6,
        "validator_type": "checker",
        "sample_testcases": [1, 2],
        "custom_validator": VALIDATOR_SPEC,
        **overrides,
    }


def _manifest(members: Mapping[str, bytes | str]) -> dict[str, str]:
    return {
        name: hashlib.sha256(content.encode() if isinstance(content, str) else content).hexdigest()
        for name, content in members.items()
    }


def _problem_json(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        return dict(json.loads(archive.read("problem.json")))


# ── Reading ───────────────────────────────────────────────────────────────────


def test_a_v6_checker_package_reads_with_its_source_and_optional_references(tmp_path: Path) -> None:
    path = write_zip(tmp_path / "p.zip", checker_members(), metadata=checker_metadata())

    with read_problem_package(path) as staged:
        package = staged.package
        outputs = [None if case.output_path is None else case.output_path.read_bytes() for case in package.test_cases]
        refs = [
            None if case.reference_path is None else case.reference_path.read_bytes() for case in package.test_cases
        ]

    assert package.metadata.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert package.metadata.format_version == OUTPUT_CHECKER_FORMAT_VERSION
    assert package.validator is not None
    assert (package.validator.language_id, package.validator.source) == ("python3", SOURCE)
    # CRLF becomes LF, absent stays absent, empty stays empty, Unicode is kept.
    assert outputs == [b"Public sample 1\n", b"Public sample 2\n", None, None]
    assert refs == [b"um\ndois\n", None, b"", "ação ✓\n".encode()]
    assert package.warnings == () or all(w.code == WARN_INTEGRITY_MANIFEST_MISSING for w in package.warnings)


def test_a_checker_package_must_declare_a_source(tmp_path: Path) -> None:
    metadata = checker_metadata(custom_validator=None)

    with pytest.raises(PackageError, match="'checker' problem must declare a 'custom_validator'"):
        read(write_zip(tmp_path / "p.zip", checker_members(), metadata=metadata))


@pytest.mark.parametrize(
    ("source_file", "message"),
    [
        pytest.param("checker/validator.py", "safe file inside 'validator/'", id="outside-validator-dir"),
        pytest.param("validator/missing.py", "missing from the package", id="absent-member"),
    ],
)
def test_a_misplaced_checker_source_is_refused(tmp_path: Path, source_file: str, message: str) -> None:
    metadata = checker_metadata(custom_validator={"language_id": "python3", "source_file": source_file})

    with pytest.raises(PackageError, match=message):
        read(write_zip(tmp_path / "p.zip", checker_members(), metadata=metadata))


# ── Interactive outputs and extra validator members (#12 decisions 1 and 3) ──


def _interactive(version: int, **extra: bytes | str) -> tuple[dict[str, bytes | str], dict[str, Any]]:
    members: dict[str, bytes | str] = {"statement.md": MINIMAL_STATEMENT, "in/1.in": "1\n", SOURCE_MEMBER: SOURCE}
    members.update(extra)
    metadata = {"title": "I", "format_version": version, "validator_type": "interactive"}
    metadata["custom_validator"] = VALIDATOR_SPEC  # type: ignore[assignment]
    return members, metadata


def test_a_v6_interactive_package_with_outputs_is_refused(tmp_path: Path) -> None:
    members, metadata = _interactive(6, **{"out/1.out": "x\n"})

    with pytest.raises(PackageError, match=r"interactive problem has no expected outputs.*'out/1\.out'"):
        read(write_zip(tmp_path / "p.zip", members, metadata=metadata))


@pytest.mark.parametrize("version", [2, 5])
def test_an_older_interactive_package_with_outputs_still_only_warns(tmp_path: Path, version: int) -> None:
    members, metadata = _interactive(version, **{"out/1.out": "x\n"})

    package = read(write_zip(tmp_path / "p.zip", members, metadata=metadata))

    assert WARN_IGNORED_INTERACTIVE_OUTPUT in [warning.code for warning in package.warnings]
    assert all(case.output_path is None for case in package.test_cases)


@pytest.mark.parametrize("strategy", ["interactive-v5", "interactive-v6", "checker"])
def test_extra_validator_members_are_ignored_with_a_warning(tmp_path: Path, strategy: str) -> None:
    extra = {"validator/helper.py": "x = 1\n", "validator/notes.txt": "n\n"}
    if strategy == "checker":
        members, metadata = checker_members(**extra), checker_metadata()
    else:
        members, metadata = _interactive(5 if strategy.endswith("v5") else 6, **extra)

    package = read(write_zip(tmp_path / "p.zip", members, metadata=metadata))

    ignored = [warning.message for warning in package.warnings if warning.code == WARN_IGNORED_VALIDATOR_MEMBER]
    assert len(ignored) == 2
    assert "'validator/helper.py'" in ignored[0] and "'validator/notes.txt'" in ignored[1]
    assert package.validator is not None and package.validator.source == SOURCE


# ── Checker source integrity ──────────────────────────────────────────────


def _with_manifest(metadata: dict[str, Any], members: Mapping[str, bytes | str]) -> dict[str, Any]:
    return {**metadata, "sha256": _manifest(members)}


def test_the_manifest_covers_the_checker_source(tmp_path: Path) -> None:
    members = checker_members()
    metadata = _with_manifest(checker_metadata(), members)
    tampered = {**members, SOURCE_MEMBER: "import sys\nsys.exit(1)\n"}

    assert SOURCE_MEMBER in metadata["sha256"]
    assert read(write_zip(tmp_path / "ok.zip", members, metadata=metadata)).validator is not None
    with pytest.raises(PackageError, match=f"Integrity check failed for '{SOURCE_MEMBER}'"):
        read(write_zip(tmp_path / "bad.zip", tampered, metadata=metadata))


# ── Writing ───────────────────────────────────────────────────────────────────


def test_a_checker_export_is_written_at_version_6_with_source_and_digests(tmp_path: Path) -> None:
    source = write_zip(tmp_path / "in.zip", checker_members(), metadata=checker_metadata())
    with read_problem_package(source) as staged:
        written = build_package(staged.package, tmp_path / "out.zip", profile="full")

    document = _problem_json(written)
    assert document["format_version"] == written_format_version(ProblemValidatorType.OUTPUT_CHECKER) == 6
    assert document["validator_type"] == "checker"
    assert document["custom_validator"] == VALIDATOR_SPEC
    assert "checker_semantics" not in document
    assert "checker_semantics_sha256" not in document
    with zipfile.ZipFile(written) as archive:
        assert archive.read(SOURCE_MEMBER).decode() == SOURCE
        assert document["sha256"][SOURCE_MEMBER] == hashlib.sha256(SOURCE.encode()).hexdigest()
        # Only the present references are shipped; case 2 has none.
        assert {name for name in archive.namelist() if name.startswith(("out/", "reference/"))} == {
            "out/0001.out",
            "out/0002.out",
            "reference/0001.ref",
            "reference/0003.ref",
            "reference/0004.ref",
        }


def test_other_strategies_keep_the_current_version_and_omit_the_checker_keys(tmp_path: Path) -> None:
    members = {"statement.md": MINIMAL_STATEMENT, "in/1.in": "1\n", "out/1.out": "1\n"}
    source = write_zip(
        tmp_path / "in.zip", members, metadata={"title": "S", "format_version": 6, "validator_type": "standard"}
    )
    with read_problem_package(source) as staged:
        written = build_package(staged.package, tmp_path / "out.zip", profile="full")

    document = _problem_json(written)
    assert document["format_version"] == FORMAT_VERSION
    assert "checker_semantics" not in document
    assert "checker_semantics_sha256" not in document


def test_a_checker_without_a_source_is_written_only_when_importability_is_waived(tmp_path: Path) -> None:
    source = write_zip(tmp_path / "in.zip", checker_members(), metadata=checker_metadata())
    with read_problem_package(source) as staged:
        bare = staged.package.__class__(
            metadata=staged.package.metadata,
            statement=staged.package.statement,
            test_cases=staged.package.test_cases,
            image=None,
            validator=None,
            interactions=(),
            warnings=(),
        )
        with pytest.raises(PackageError, match="has no checker source"):
            build_package(bare, tmp_path / "refused.zip", profile="full")
        written = build_package(bare, tmp_path / "waived.zip", profile="full", require_importable=False)

    assert _problem_json(written)["validator_type"] == "checker"


def test_the_public_bundle_carries_no_checker_source_and_no_secret_references(tmp_path: Path) -> None:
    metadata = checker_metadata(sample_testcases=[1, 2])
    source = write_zip(tmp_path / "in.zip", checker_members(), metadata=metadata)
    with read_problem_package(source) as staged:
        written = build_package(staged.package, tmp_path / "public.zip", profile="public")

    with zipfile.ZipFile(written) as archive:
        names = set(archive.namelist())
        payload = b"".join(archive.read(name) for name in names)
    assert "problem.json" not in names
    assert not any(name.startswith("validator/") for name in names)
    assert not any(name.startswith("reference/") for name in names)
    assert {name for name in names if name.startswith(("in/", "out/"))} == {
        "in/0001.in",
        "in/0002.in",
        "out/0001.out",
        "out/0002.out",
    }
    assert b"sys.exit" not in payload and "ação".encode() not in payload


def test_a_checker_package_round_trips_unchanged(tmp_path: Path) -> None:
    source = write_zip(tmp_path / "in.zip", checker_members(), metadata=checker_metadata())
    with read_problem_package(source) as first:
        written = build_package(first.package, tmp_path / "out.zip", profile="full")
        first_outputs = [
            None if c.reference_path is None else c.reference_path.read_bytes() for c in first.package.test_cases
        ]
        first_validator = first.package.validator
    with read_problem_package(written) as second:
        second_outputs = [
            None if c.reference_path is None else c.reference_path.read_bytes() for c in second.package.test_cases
        ]
        second_meta = second.package.metadata
        second_validator = second.package.validator

    assert second_meta.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert second_validator == first_validator
    assert second_outputs == first_outputs


# ── Version set ───────────────────────────────────────────────────────────────


def test_versions_1_to_6_stay_supported_across_the_deferred_bump() -> None:
    """Holds both before and after ``FORMAT_VERSION`` is incremented to 6."""
    assert SUPPORTED_FORMAT_VERSIONS == (1, 2, 3, 4, 5, 6)
    assert FORMAT_VERSION in SUPPORTED_FORMAT_VERSIONS
    assert OUTPUT_CHECKER_FORMAT_VERSION == 6
    assert written_format_version(ProblemValidatorType.STANDARD) == FORMAT_VERSION
    assert written_format_version(ProblemValidatorType.INTERACTIVE) == FORMAT_VERSION


@pytest.mark.parametrize("stream", ["in/0002.in", "out/0002.out"])
def test_declared_checker_samples_require_both_public_streams(tmp_path: Path, stream: str) -> None:
    """The public sample flag cannot substitute for either required file."""
    members = checker_members()
    del members[stream]
    path = write_zip(tmp_path / "sample.zip", members, metadata=checker_metadata())
    with pytest.raises(PackageError), read_problem_package(path):
        pass


def test_checker_secret_outputs_are_ignored_and_reference_follows_the_input(tmp_path: Path) -> None:
    """Source ordinals are associated before the package assigns local ordinals."""
    members = {
        "statement.md": MINIMAL_STATEMENT,
        SOURCE_MEMBER: SOURCE,
        "reference/070.ref": b"secret data",
        "out/0070.out": b"\xff ignored",
        "in/00070.in": b"secret input",
        "reference/020.ref": b"sample private",
        "out/20.out": b"public output",
        "in/00020.in": b"public input",
    }
    path = write_zip(tmp_path / "ordered.zip", members, metadata=checker_metadata(sample_testcases=[20]))
    with read_problem_package(path) as staged:
        sample, secret = staged.package.test_cases
        assert sample.input_path.read_bytes() == b"public input"
        assert sample.output_path is not None and sample.output_path.read_bytes() == b"public output"
        assert sample.reference_path is not None and sample.reference_path.read_bytes() == b"sample private"
        assert secret.input_path.read_bytes() == b"secret input"
        assert secret.output_path is None
        assert secret.reference_path is not None and secret.reference_path.read_bytes() == b"secret data"
        assert any(w.code == "ignored_secret_checker_output" for w in staged.package.warnings)


def test_competing_checker_references_are_refused(tmp_path: Path) -> None:
    """Different zero padding cannot create two private files for one input."""
    members = checker_members(**{"reference/01.ref": b"duplicate"})
    path = write_zip(tmp_path / "duplicate.zip", members, metadata=checker_metadata())
    with pytest.raises(PackageError, match="both provide the reference"), read_problem_package(path):
        pass
