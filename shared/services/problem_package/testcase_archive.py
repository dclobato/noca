#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared versioned discovery and parsing for multi-case test-case archives."""

from __future__ import annotations

import io
import re
import unicodedata
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from shared.problem_statement_markdown import validate_explanation_content
from shared.services.problem_package.archive_safety import validate_archive
from shared.services.problem_package.constants import (
    EXPLANATION_RE,
    FORMAT_VERSION,
    MAX_TEST_CASE_ORDINAL,
    MIN_TEST_CASE_ORDINAL,
    TESTCASE_DIR_RE,
    TESTCASE_FLAT_RE,
)
from shared.services.problem_package.errors import (
    WARN_IGNORED_INTERACTIVE_OUTPUT,
    WARN_UNRECOGNIZED_MEMBER,
    PackageWarning,
)
from shared.services.problem_package.testcase_index import SourceKey, TestCaseMemberIndex, numeric_key
from shared.services.problem_package.testcase_pairing import select_testcases

TestCaseStream = Literal["input", "output", "explanation"]
TestCaseLayout = Literal["directory", "flat"]


@dataclass(frozen=True, slots=True)
class ClassifiedTestCaseMember:
    """One recognized archive member with its source identity."""

    name: str
    stream: TestCaseStream
    key: SourceKey
    layout: TestCaseLayout | None


@dataclass
class ParsedTestCases:
    """Remapped byte pairs, associated explanations, and displayable warnings."""

    pairs: dict[int, tuple[bytes, bytes | None]]
    explanations: dict[int, str] = field(default_factory=dict)
    warnings: list[PackageWarning] = field(default_factory=list)


def classify_testcase_member(name: str, *, format_version: int = FORMAT_VERSION) -> ClassifiedTestCaseMember | None:
    """Classify a member under its package version without choosing a pair."""
    if format_version < 5:
        match = TESTCASE_DIR_RE.match(name)
        if match:
            stream: TestCaseStream = "input" if match[1].lower() == "in" else "output"
            return ClassifiedTestCaseMember(name, stream, _ordinal(match[2], name), "directory")
        match = TESTCASE_FLAT_RE.match(name)
        if match:
            stream = "input" if match[2].lower() == "in" else "output"
            return ClassifiedTestCaseMember(name, stream, _ordinal(match[1], name), "flat")
        match = EXPLANATION_RE.match(name)
        if match:
            return ClassifiedTestCaseMember(name, "explanation", _ordinal(match[1], name), None)
        return None

    parts = unicodedata.normalize("NFC", name).casefold().split("/")
    if len(parts) == 2 and parts[0] == "explanation":
        match = re.fullmatch(r"([0-9]+)\.txt", parts[1])
        if match and (identity := numeric_key(match[1])) is not None:
            return ClassifiedTestCaseMember(name, "explanation", identity, None)
        return None
    if len(parts) == 2 and parts[0] in {"in", "input", "out", "output", "sol", "solution"}:
        stream = "input" if parts[0] in {"in", "input"} else "output"
        key = parts[1]
        suffixes = (".in",) if stream == "input" else (".out", ".sol", ".ans")
        for suffix in suffixes:
            if key.endswith(suffix):
                key = key[: -len(suffix)]
                break
        if key:
            return ClassifiedTestCaseMember(name, stream, key, "directory")
    if len(parts) == 1 or (len(parts) == 2 and parts[0] in {"test", "tests"}):
        match = re.fullmatch(r"(.+)\.(in|out|sol|ans)", parts[-1])
        if match:
            stream = "input" if match[2] == "in" else "output"
            return ClassifiedTestCaseMember(name, stream, match[1], "flat")
    return None


def index_testcase_members(
    names: Iterable[str],
    *,
    format_version: int = FORMAT_VERSION,
    require_output: bool = True,
) -> TestCaseMemberIndex:
    """Discover candidates and reject mixed layouts and competing streams."""
    members: list[ClassifiedTestCaseMember] = []
    warnings: list[PackageWarning] = []
    for name in names:
        member = classify_testcase_member(name, format_version=format_version)
        if member is None:
            if format_version >= 5:
                warnings.append(PackageWarning(WARN_UNRECOGNIZED_MEMBER, f"Unrecognized member {name!r} was ignored."))
        else:
            members.append(member)
    relevant = [
        m for m in members if m.stream == "input" or ((require_output or format_version < 5) and m.stream == "output")
    ]
    numeric_only = all(numeric_key(m.key) is not None for m in relevant)
    layouts = {m.layout for m in relevant}
    if len(layouts) > 1:
        raise ValueError("Archive mixes flat and directory test-case layouts; use one layout only.")
    inputs: dict[SourceKey, str] = {}
    outputs: dict[SourceKey, str] = {}
    explanations: dict[SourceKey, str] = {}
    for member in members:
        if member.stream == "output" and not require_output and format_version >= 5:
            continue
        key = member.key
        if member.stream == "explanation":
            _insert(explanations, key, member)
        else:
            if numeric_only and format_version >= 5:
                key = numeric_key(key) or key
            _insert(inputs if member.stream == "input" else outputs, key, member)
    if not require_output and any(m.stream == "output" for m in members):
        warnings.append(
            PackageWarning(
                WARN_IGNORED_INTERACTIVE_OUTPUT, "Expected-output files were ignored for this interactive problem."
            )
        )
    return TestCaseMemberIndex(inputs, outputs, explanations, warnings, format_version)


def _insert[K](target: dict[K, str], key: K, member: ClassifiedTestCaseMember) -> None:
    """Reject a second candidate rather than selecting by archive order."""
    if key in target:
        raise ValueError(
            f"Members {target[key]!r} and {member.name!r} both provide the {member.stream} stream of test case {key!r}."
        )
    target[key] = member.name


def parse_testcases_zip(zip_bytes: bytes, *, require_output: bool = True) -> ParsedTestCases:
    """Parse a bare ZIP with v5 discovery, shared safety, and associations."""
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            names, warnings = validate_archive(archive)
            parsed = parse_testcases_archive(archive, names, require_output=require_output)
            parsed.warnings[:0] = warnings
            return parsed
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid ZIP file: {exc}") from exc


def parse_testcases_archive(
    archive: zipfile.ZipFile,
    names: Iterable[str],
    *,
    require_output: bool = True,
) -> ParsedTestCases:
    """Read cases from an open archive whose member names already passed safety checks."""
    index = index_testcase_members(names, require_output=require_output)
    selection = select_testcases(index, require_output=require_output)
    pairs: dict[int, tuple[bytes, bytes | None]] = {}
    explanations: dict[int, str] = {}
    for ordinal, key in enumerate(selection.keys, start=1):
        input_bytes = _read_side(archive, index.inputs[key])
        output_bytes = _read_side(archive, index.outputs[key]) if require_output else None
        pairs[ordinal] = input_bytes, output_bytes
        if name := selection.explanations.get(key):
            explanations[ordinal] = decode_testcase_explanation(archive.read(name), ordinal)
    return ParsedTestCases(pairs, explanations, selection.warnings)


def _read_side(archive: zipfile.ZipFile, name: str) -> bytes:
    """Validate a retained side as UTF-8 before returning normalized bytes."""
    data = archive.read(name)
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Test-case member {name!r} is not valid UTF-8 text.") from exc
    return normalize_testcase_bytes(data)


def normalize_testcase_bytes(data: bytes) -> bytes:
    """Normalize CRLF and lone CR to LF in test-case bytes."""
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def normalize_testcase_text(text: str) -> str:
    """Normalize CRLF and lone CR to LF in test-case text."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _ordinal(raw: str, name: str) -> int:
    """Return a legacy source ordinal within the historical bounds."""
    value = int(raw)
    if not MIN_TEST_CASE_ORDINAL <= value <= MAX_TEST_CASE_ORDINAL:
        raise ValueError(
            f"Archive member {name!r} uses ordinal {value}, outside the supported range "
            f"{MIN_TEST_CASE_ORDINAL}..{MAX_TEST_CASE_ORDINAL}."
        )
    return value


def decode_testcase_explanation(data: bytes, ordinal: int) -> str:
    """Decode one retained explanation without changing its content."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Explanation for ordinal {ordinal} is not valid UTF-8.") from exc
    if errors := validate_explanation_content(text):
        raise ValueError(f"Explanation for ordinal {ordinal}: {'; '.join(errors)}")
    return text
