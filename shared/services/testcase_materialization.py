#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Build complete staged test-case directories from case plans."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from shared.services.durable_fs import write_file_durably
from shared.services.problem_package.testcase_archive import normalize_testcase_bytes
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy
from shared.services.problem_save_errors import PendingOpsError
from shared.services.testcase_reference_upload import require_testcase_text

if TYPE_CHECKING:
    from shared.services.testcase_save_plan import DesiredCase

_TEMP_PREFIX = ".noca-plan-"
_EXTENSIONS = {"in", "out", "ref"}


class MissingCarriedCase(PendingOpsError):
    """A required file from an existing case is missing."""


@dataclass(frozen=True, slots=True)
class MaterializedCase:
    """The case plan and normalized sizes staged for publication."""

    plan: DesiredCase
    input_size_bytes: int
    output_size_bytes: int | None
    reference_size_bytes: int | None = None


def materialize(
    desired: Sequence[DesiredCase],
    staged_dir: Path,
    *,
    output_policy: TestCaseOutputPolicy = TestCaseOutputPolicy.REQUIRED,
) -> list[MaterializedCase]:
    """Stage three independent files per case, carrying untouched files by rename."""
    staged_dir.mkdir(parents=True, exist_ok=True)
    for path in sorted(staged_dir.iterdir()):
        if path.is_file() and path.suffix[1:] in _EXTENSIONS and not path.name.startswith(_TEMP_PREFIX):
            path.rename(staged_dir / f"{_TEMP_PREFIX}{path.name}")

    cases = [_materialize_case(staged_dir, case, output_policy) for case in desired]
    for path in list(staged_dir.iterdir()):
        if path.is_file() and path.name.startswith(_TEMP_PREFIX):
            path.unlink()
    return cases


def _materialize_case(staged_dir: Path, case: DesiredCase, policy: TestCaseOutputPolicy) -> MaterializedCase:
    """Apply the final sample flag before writing any optional stream."""
    content = case.content
    checker = policy is TestCaseOutputPolicy.OPTIONAL
    if content and (content.carry_input or content.carry_reference_output or content.carry_output):
        if not checker:
            raise PendingOpsError("Only an output-checker case can carry files in a partial replacement.")
        if content.carry_input and content.carry_reference_output and not case.is_sample:
            raise PendingOpsError("Only a checker sample can replace its sample output.")
    input_size = _stage_file(
        staged_dir, case, "in", content.input_bytes if content else None, content is None or content.carry_input
    )
    if input_size is None:
        raise MissingCarriedCase(f"Test case #{case.ordinal} has no input file. Replace the case to restore it.")

    output_size = None
    if policy is TestCaseOutputPolicy.REQUIRED or (checker and case.is_sample):
        output = content.output_bytes if content else None
        if checker and output is not None:
            require_testcase_text(output, f"Sample test case #{case.ordinal} output")
        output_size = _stage_file(staged_dir, case, "out", output, content is None or content.carry_output)
        if output_size is None:
            label = "sample output" if checker else "expected-output file"
            raise MissingCarriedCase(
                f"Test case #{case.ordinal} has no {label} on disk. Supply an output for this case."
            )

    reference_size = None
    if checker:
        reference_size = _stage_file(
            staged_dir,
            case,
            "ref",
            content.reference_bytes if content else None,
            content is None or content.carry_reference_output,
        )
    return MaterializedCase(case, input_size, output_size, reference_size)


def _stage_file(staged_dir: Path, case: DesiredCase, extension: str, content: bytes | None, carry: bool) -> int | None:
    """Rename a carried file or write normalized bytes without touching live inodes."""
    final = staged_dir / f"{case.ordinal:03d}.{extension}"
    if carry:
        if case.source_ordinal is None:
            raise PendingOpsError("Only an existing test case can carry a file.")
        parked = staged_dir / f"{_TEMP_PREFIX}{case.source_ordinal:03d}.{extension}"
        try:
            parked.rename(final)
        except FileNotFoundError:
            return None
        return final.stat().st_size
    if content is None:
        return None
    normalized = normalize_testcase_bytes(content)
    write_file_durably(final, normalized)
    return len(normalized)
