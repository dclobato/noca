#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared utility for parsing **bulk test-case** ZIP archives.

Problem packages and bare bulk test-case uploads use the same classifier,
pairing rules, ordinal checks, and normalization implementation in
``shared.services.problem_package.testcase_archive``. This module preserves the
historical public imports and owns only the separate single-case ZIP helpers.

V5 discovery accepts arbitrary paired names in input/output alias directories,
flat root members, and direct children of ``test/`` or ``tests/``. Numeric keys
sort first by value, then named keys by normalized Unicode code point. Numeric
source metadata follows its case before contiguous local numbering. Full problem
packages declaring versions 1–4 retain the legacy rules in the shared reader.

**Line-ending contract**: test case content is treated as UTF-8 text with Unix
line endings (LF only). ``normalize_testcase_bytes`` and
``normalize_testcase_text`` enforce this contract; both are applied inside
``parse_testcases_zip`` and must also be called at every other write boundary
(form submissions, file writes, DB inserts).
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field
from typing import Literal

from shared.services.problem_package.archive_safety import validate_archive
from shared.services.problem_package.errors import (
    WARN_IGNORED_INTERACTIVE_OUTPUT,
    WARN_UNRECOGNIZED_MEMBER,
    PackageWarning,
)
from shared.services.problem_package.testcase_archive import (
    ParsedTestCases,
    classify_testcase_member,
    decode_testcase_explanation,
    normalize_testcase_bytes,
    normalize_testcase_text,
    parse_testcases_archive,
)
from shared.services.problem_package.testcase_archive import (
    parse_testcases_zip as parse_testcases_zip,
)
from shared.services.problem_package.testcase_names import testcase_member_names
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy

__all__ = [
    "MAX_INLINE_TESTCASE_BYTES",
    "ParsedTestCases",
    "SingleTestCase",
    "build_single_testcase_zip",
    "inline_oversized_side",
    "normalize_testcase_bytes",
    "normalize_testcase_text",
    "parse_single_testcase_zip",
    "parse_testcases_zip",
]

#: Maximum normalized (LF) UTF-8 byte length of a single test-case side (input
#: or output) that may be edited inline through a textarea. Larger cases must be
#: edited offline via the single-case ZIP download/replace round-trip. This is
#: the single source of truth for the inline-edit gate in both Arena and Web.
MAX_INLINE_TESTCASE_BYTES = 10 * 1024


def inline_oversized_side(input_bytes: bytes, output_bytes: bytes | None) -> Literal["input", "output"] | None:
    """Return the first normalized side that exceeds the inline-edit limit.

    Routes own their row labels and guidance, but normalization and the numerical
    boundary are shared policy. Keeping the decision here prevents Web and Arena
    from drifting on whether CRLF bytes count before or after normalization.
    """
    if len(normalize_testcase_bytes(input_bytes)) > MAX_INLINE_TESTCASE_BYTES:
        return "input"
    if output_bytes is not None and len(normalize_testcase_bytes(output_bytes)) > MAX_INLINE_TESTCASE_BYTES:
        return "output"
    return None


@dataclass
class SingleTestCase:
    """A single test case parsed from (or destined for) a one-case ZIP.

    Attributes:
        input_bytes: Normalized (LF) UTF-8 input content.
        output_bytes: Normalized (LF) UTF-8 expected-output content, ``None`` for
            an interactive problem's case and for a checker case without a
            reference output; ``b""`` for a present empty file.
        explanation: Optional author note, ``None`` when absent.
    """

    input_bytes: bytes
    output_bytes: bytes | None
    explanation: str | None = None
    warnings: list[PackageWarning] = field(default_factory=list)
    reference_bytes: bytes | None = None


_SINGLE_TC_NAMES = {"input.txt": "input", "output.txt": "output", "explanation.txt": "explanation"}


def parse_single_testcase_zip(
    zip_bytes: bytes,
    *,
    output_policy: TestCaseOutputPolicy = TestCaseOutputPolicy.REQUIRED,
) -> SingleTestCase:
    """Parse one usable case and translate corrupt ZIP members to import errors."""
    try:
        return _parse_single_testcase_zip(zip_bytes, output_policy=output_policy)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid ZIP file: {exc}") from exc


def _parse_single_testcase_zip(
    zip_bytes: bytes,
    *,
    output_policy: TestCaseOutputPolicy = TestCaseOutputPolicy.REQUIRED,
) -> SingleTestCase:
    """Parse a relaxed single-case ZIP or the legacy input.txt/output.txt layout.

    Legacy entry names are matched case-insensitively. A relaxed layout must
    resolve to exactly one usable case. Either layout accepts ``explanation.txt``;
    it must not compete with a numbered explanation. Content bytes are normalized to LF. There is
    no inline editing cap; the shared archive ceilings still apply.

    Args:
        zip_bytes: Raw bytes of the uploaded ZIP file.
        output_policy: ``REQUIRED`` demands ``output.txt``; ``IGNORED``
            (interactive) drops it with a warning; ``OPTIONAL`` (checker) reads
            it only when present, and an output without its input is refused.

    Returns:
        SingleTestCase: The parsed and normalized case plus optional explanation.

    Raises:
        ValueError: If the bytes are not a valid ZIP, if a required entry is
            missing, if a side is not valid UTF-8, or if the explanation is not
            valid UTF-8.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid ZIP file.") from exc

    with archive:
        names, warnings = validate_archive(archive)
        found: dict[str, str] = {}
        for name in names:
            key = _SINGLE_TC_NAMES.get(name.rsplit("/", 1)[-1].lower())
            if key is not None and classify_testcase_member(name) is None:
                if key in found:
                    raise ValueError(f"Members {found[key]!r} and {name!r} both provide {key}.txt.")
                found[key] = name
        if "input" not in found and "output" not in found:
            explanation_name = found.get("explanation")
            case_names = [name for name in names if name != explanation_name]
            parsed = parse_testcases_archive(archive, case_names, output_policy=output_policy, keep_checker_output=True)
            if len(parsed.pairs) != 1:
                raise ValueError("Single-case ZIP must contain exactly one usable test case.")
            input_bytes, output_bytes = parsed.pairs[1]
            explanation = parsed.explanations.get(1)
            if explanation_name is not None:
                if parsed.explanations:
                    raise ValueError(
                        f"Single-case ZIP has competing explanations: {explanation_name!r} "
                        "and a numbered explanation member."
                    )
                explanation = decode_testcase_explanation(archive.read(explanation_name), 1).strip() or None
            return SingleTestCase(
                input_bytes, output_bytes, explanation, warnings + parsed.warnings, parsed.references.get(1)
            )

        # A legacy representation and a relaxed representation must not compete.
        for name in names:
            if (
                name not in found.values()
                and classify_testcase_member(name, allow_reference=output_policy is TestCaseOutputPolicy.OPTIONAL)
                is not None
            ):
                raise ValueError(f"Single-case ZIP mixes input.txt/output.txt with competing member {name!r}.")
        if "input" not in found:
            raise ValueError("Single-case ZIP must contain input.txt.")
        if output_policy is TestCaseOutputPolicy.REQUIRED and "output" not in found:
            raise ValueError("Single-case ZIP must contain output.txt.")
        for name in names:
            if name not in found.values():
                warnings.append(PackageWarning(WARN_UNRECOGNIZED_MEMBER, f"Unrecognized member {name!r} was ignored."))
        read_output = output_policy is not TestCaseOutputPolicy.IGNORED and "output" in found
        sides: dict[str, bytes] = {}
        for side in ("input", "output") if read_output else ("input",):
            data = archive.read(found[side])
            if side == "output" and output_policy is TestCaseOutputPolicy.OPTIONAL:
                sides[side] = data
                continue
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"{side}.txt is not valid UTF-8 text.") from exc
            sides[side] = normalize_testcase_bytes(data)
        if output_policy is TestCaseOutputPolicy.IGNORED and "output" in found:
            warnings.append(
                PackageWarning(
                    WARN_IGNORED_INTERACTIVE_OUTPUT, "Expected-output files were ignored for this interactive problem."
                )
            )
        explanation = None
        if "explanation" in found:
            explanation = decode_testcase_explanation(archive.read(found["explanation"]), 1).strip() or None
        return SingleTestCase(sides["input"], sides.get("output"), explanation, warnings)


def build_single_testcase_zip(
    input_bytes: bytes,
    output_bytes: bytes | None,
    explanation: str | None,
    *,
    checker: bool = False,
    reference_bytes: bytes | None = None,
) -> bytes:
    """Build a single-case download ZIP with clear ``input.txt`` / ``output.txt``.

    Args:
        input_bytes: Input content (written as-is).
        output_bytes: Expected-output content (written as-is), or ``None`` for an
            interactive problem's case, whose ZIP carries no ``output.txt``.
        explanation: Optional author note; included as ``explanation.txt`` when
            non-empty.

    Returns:
        bytes: The in-memory ZIP archive contents.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        names = testcase_member_names(1, 4)
        archive.writestr(names.input if checker else "input.txt", input_bytes)
        if output_bytes is not None:
            archive.writestr(names.output if checker else "output.txt", output_bytes)
        if checker and reference_bytes is not None:
            archive.writestr(names.reference, reference_bytes)
        if explanation:
            archive.writestr("explanation.txt", explanation.encode("utf-8"))
    return buffer.getvalue()
