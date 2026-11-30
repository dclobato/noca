#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Archive safety scan and member classification, run before any extraction.

Nothing is written to disk until this pass has accepted the whole archive: an
unsafe member must never reach the filesystem, and a package that would silently
lose a test case must be refused rather than half-imported.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from enum import StrEnum

from shared.enumerations import ProblemValidatorType
from shared.services.custom_validator import VALIDATOR_PACKAGE_DIR
from shared.services.problem_image import EXT_TO_MIME
from shared.services.problem_package.archive_safety import validate_archive
from shared.services.problem_package.constants import (
    EDITORIAL_MD_MEMBER,
    FORMAT_VERSION,
    INTERACTION_EXPLAIN_RE,
    INTERACTION_RE,
    MAX_TEST_CASE_ORDINAL,
    MIN_TEST_CASE_ORDINAL,
    OUTPUT_CHECKER_FORMAT_VERSION,
    PROBLEM_JSON_MEMBER,
    STATEMENT_MD_MEMBER,
    STATEMENT_PDF_MEMBER,
)
from shared.services.problem_package.errors import WARN_UNRECOGNIZED_MEMBER, PackageError, PackageWarning
from shared.services.problem_package.metadata import decode_problem_json, parse_metadata
from shared.services.problem_package.model import PackageMetadata
from shared.services.problem_package.testcase_archive import classify_testcase_member, index_testcase_members
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy, output_policy_for


class MemberKind(StrEnum):
    """What a recognized archive member is."""

    PROBLEM_JSON = "problem_json"
    STATEMENT_MD = "statement_md"
    STATEMENT_PDF = "statement_pdf"
    EDITORIAL = "editorial"
    TESTCASE_INPUT = "testcase_input"
    TESTCASE_OUTPUT = "testcase_output"
    TESTCASE_REFERENCE = "testcase_reference"
    EXPLANATION = "explanation"
    INTERACTION = "interaction"
    INTERACTION_EXPLAIN = "interaction_explain"
    VALIDATOR = "validator"
    IMAGE = "image"


@dataclass(frozen=True, slots=True)
class RecognizedMember:
    """One archive member the reader will extract."""

    name: str
    kind: MemberKind
    ordinal: int | None
    size: int


@dataclass(slots=True)
class ArchivePlan:
    """The accepted, classified contents of an archive."""

    members: list[RecognizedMember] = field(default_factory=list)
    metadata: PackageMetadata | None = None
    warnings: list[PackageWarning] = field(default_factory=list)

    def by_kind(self, kind: MemberKind) -> list[RecognizedMember]:
        """Return every recognized member of one kind, in archive order."""
        return [member for member in self.members if member.kind is kind]

    def first(self, kind: MemberKind) -> RecognizedMember | None:
        """Return the single member of one kind, or ``None``."""
        found = self.by_kind(kind)
        return found[0] if found else None


def scan_archive(archive: zipfile.ZipFile) -> ArchivePlan:
    """Validate archive safety and classify its members.

    Raises:
        PackageError: On any unsafe entry, collision, ceiling breach, or layout
            the format cannot represent without losing data.
    """
    names, warnings = validate_archive(archive)
    metadata = None
    if PROBLEM_JSON_MEMBER in names:
        try:
            metadata = parse_metadata(decode_problem_json(archive.read(PROBLEM_JSON_MEMBER)))
        except zipfile.BadZipFile as exc:
            raise PackageError(f"Member {PROBLEM_JSON_MEMBER!r} is corrupt: {exc}") from exc
    version = metadata.format_version if metadata is not None else FORMAT_VERSION
    output_policy = (
        output_policy_for(metadata.validator_type) if metadata is not None else TestCaseOutputPolicy.REQUIRED
    )
    plan = ArchivePlan(warnings=warnings, metadata=metadata)
    logical_members: dict[tuple[MemberKind, int], str] = {}
    for name in names:
        try:
            classified = _classify(
                name,
                archive.getinfo(name).file_size,
                format_version=version,
                allow_reference=output_policy is TestCaseOutputPolicy.OPTIONAL,
            )
        except ValueError as exc:
            raise PackageError(str(exc)) from exc
        if classified is None:
            if version >= 5:
                plan.warnings.append(
                    PackageWarning(WARN_UNRECOGNIZED_MEMBER, f"Unrecognized member {name!r} was ignored.")
                )
            continue
        if classified.ordinal is not None:
            _record_logical_member(logical_members, classified, name)
        plan.members.append(classified)
    _refuse_interactive_outputs(plan)
    try:
        index_testcase_members(
            (member.name for member in plan.members),
            format_version=version,
            output_policy=output_policy,
        )
    except ValueError as exc:
        raise PackageError(str(exc)) from exc
    return plan


def _refuse_interactive_outputs(plan: ArchivePlan) -> None:
    """Refuse ``.out`` members in a version-6 or later interactive package.

    An interactive problem has no expected output. Older versions drop such
    files with ``ignored_interactive_output``, and so do test-case ZIP uploads,
    which never reach this scan. The rule keys on the version the package
    itself declares, so neither changes behavior when ``FORMAT_VERSION`` is
    incremented to 6.

    Raises:
        PackageError: Naming every ``.out`` member of such a package.
    """
    metadata = plan.metadata
    if (
        metadata is None
        or metadata.validator_type is not ProblemValidatorType.INTERACTIVE
        or metadata.format_version < OUTPUT_CHECKER_FORMAT_VERSION
    ):
        return
    outputs = sorted(member.name for member in plan.members if member.kind is MemberKind.TESTCASE_OUTPUT)
    if outputs:
        raise PackageError(
            f"An interactive problem has no expected outputs, but this version-{metadata.format_version} "
            f"package carries {', '.join(repr(name) for name in outputs)}; remove them."
        )


def _record_logical_member(
    logical_members: dict[tuple[MemberKind, int], str],
    member: RecognizedMember,
    name: str,
) -> None:
    """Reject duplicate sample-interaction members; case streams use the shared index."""
    ordinal = member.ordinal or 0
    previous = logical_members.get((member.kind, ordinal))
    if previous is not None:
        label = member.kind.value.replace("_", " ")
        raise PackageError(f"Members {previous!r} and {name!r} both provide {label} ordinal {ordinal}.")
    logical_members[(member.kind, ordinal)] = name


def _classify(name: str, size: int, *, format_version: int, allow_reference: bool = False) -> RecognizedMember | None:
    """Return the recognized member for ``name``, or ``None`` when unknown."""
    if name == PROBLEM_JSON_MEMBER:
        return RecognizedMember(name, MemberKind.PROBLEM_JSON, None, size)
    if name == STATEMENT_MD_MEMBER:
        return RecognizedMember(name, MemberKind.STATEMENT_MD, None, size)
    if name == STATEMENT_PDF_MEMBER:
        return RecognizedMember(name, MemberKind.STATEMENT_PDF, None, size)
    if name == EDITORIAL_MD_MEMBER:
        return RecognizedMember(name, MemberKind.EDITORIAL, None, size)

    testcase = classify_testcase_member(name, format_version=format_version, allow_reference=allow_reference)
    if testcase is not None:
        kind = {
            "input": MemberKind.TESTCASE_INPUT,
            "output": MemberKind.TESTCASE_OUTPUT,
            "reference": MemberKind.TESTCASE_REFERENCE,
            "explanation": MemberKind.EXPLANATION,
        }[testcase.stream]
        return RecognizedMember(name, kind, None, size)

    for pattern, kind in (
        (INTERACTION_RE, MemberKind.INTERACTION),
        (INTERACTION_EXPLAIN_RE, MemberKind.INTERACTION_EXPLAIN),
    ):
        match = pattern.match(name)
        if match:
            return RecognizedMember(name, kind, _ordinal(match.group(1), name), size)

    if name.startswith(f"{VALIDATOR_PACKAGE_DIR}/") and "/" not in name[len(VALIDATOR_PACKAGE_DIR) + 1 :]:
        return RecognizedMember(name, MemberKind.VALIDATOR, None, size)
    if "/" not in name and name.rsplit(".", 1)[-1].lower() in EXT_TO_MIME and "." in name:
        return RecognizedMember(name, MemberKind.IMAGE, None, size)
    return None


def _ordinal(raw: str, name: str) -> int:
    """Parse and range-check an ordinal read from a member name.

    The pattern accepts up to four digits so a package holding ordinals 1 and
    5000 fails loudly here rather than quietly importing only the two the old
    three-digit pattern happened to match.
    """
    value = int(raw)
    if not MIN_TEST_CASE_ORDINAL <= value <= MAX_TEST_CASE_ORDINAL:
        raise PackageError(
            f"Archive member {name!r} uses ordinal {value}, outside the supported range "
            f"{MIN_TEST_CASE_ORDINAL}..{MAX_TEST_CASE_ORDINAL}."
        )
    return value
