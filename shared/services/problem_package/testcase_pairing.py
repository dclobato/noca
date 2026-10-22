#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Pair archive streams and resolve numeric metadata before local numbering."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from shared.services.problem_package.constants import MAX_TEST_CASES
from shared.services.problem_package.errors import WARN_ORPHAN_EXPLANATION, WARN_UNMATCHED_TESTCASE, PackageWarning
from shared.services.problem_package.testcase_index import SourceKey, TestCaseMemberIndex, numeric_key


@dataclass(frozen=True, slots=True)
class TestCaseSelection:
    """Retained source identities with associated explanation members."""

    keys: list[SourceKey]
    explanations: dict[SourceKey, str]
    warnings: list[PackageWarning]


def _sort_key(key: SourceKey) -> tuple[int, int, str, str]:
    """Order positive numeric keys first and named keys by normalized code point."""
    numeric = numeric_key(key)
    return (0, len(numeric), numeric, str(key)) if numeric is not None else (1, 0, "", str(key))


def resolve_numeric_reference(identity: SourceKey, keys: Iterable[SourceKey]) -> SourceKey | None:
    """Resolve a numeric source identity, refusing ambiguous literal aliases."""
    matches = [key for key in keys if numeric_key(key) == numeric_key(identity)]
    if len(matches) > 1:
        raise ValueError(f"Numeric source reference {identity} is ambiguous between case keys {matches!r}.")
    return matches[0] if matches else None


def select_testcases(index: TestCaseMemberIndex, *, require_output: bool) -> TestCaseSelection:
    """Pair and sort source keys and attach explanations before renumbering."""
    warnings = list(index.warnings)
    if require_output:
        missing_outputs = set(index.inputs) - set(index.outputs)
        missing_inputs = set(index.outputs) - set(index.inputs)
        for unmatched, stream, paths in (
            (missing_outputs, "output", index.inputs),
            (missing_inputs, "input", index.outputs),
        ):
            if unmatched:
                files = [paths[key] for key in sorted(unmatched, key=_sort_key)]
                message = f"Files without matching {stream}: {files!r}."
                if index.format_version < 5:
                    label = (
                        "Input files without matching output"
                        if stream == "output"
                        else "Output files without matching input"
                    )
                    raise ValueError(f"{label}: ordinals {sorted(unmatched, key=_sort_key)}")
                warnings.append(PackageWarning(WARN_UNMATCHED_TESTCASE, message))
        kept = set(index.inputs) & set(index.outputs)
    else:
        kept = set(index.inputs)
    keys = sorted(kept, key=_sort_key)
    if not keys:
        raise ValueError("No valid test cases found in ZIP.")
    if len(keys) > MAX_TEST_CASES:
        raise ValueError(f"Too many test cases: {len(keys)} (max {MAX_TEST_CASES}).")
    explanations: dict[SourceKey, str] = {}
    for identity, path in sorted(index.explanations.items()):
        key = resolve_numeric_reference(identity, keys)
        if key is None:
            warnings.append(
                PackageWarning(
                    WARN_ORPHAN_EXPLANATION, f"Explanation {path!r} has no matching test case and was ignored."
                )
            )
        else:
            explanations[key] = path
    return TestCaseSelection(keys, explanations, warnings)
