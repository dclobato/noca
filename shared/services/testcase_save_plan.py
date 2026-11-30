#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""From pending test-case operations to a complete staged directory.

The editor's Save never edits the problem's live test-case directory. It builds
the *whole* desired directory in staging -- carried files included -- and the
:class:`~shared.services.problem_package.edit_swap.EditArtifactSwap` renames it
in once the transaction is ready to commit. That is what makes a failed Save
recoverable: there is exactly one rename to undo, and the author's previous
directory is quarantined rather than deleted.

Two halves, deliberately separated so the interesting one needs no filesystem:

* :func:`build_desired_cases` is pure. Given the problem's current cases and the
  parsed operations, it decides what the final list looks like and where each
  entry's content comes from.
* :func:`materialize` applies that decision inside a staging directory that has
  already been seeded with a copy of the current files.

Ordinals are the join between the two: a case's content lives at ``NNN.in`` /
``NNN.out``, so moving a case is renaming a file, and the plan carries both the
source ordinal and the final one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from shared.services.problem_save_errors import PendingOpsError
from shared.services.testcase_materialization import (
    MaterializedCase as MaterializedCase,
)
from shared.services.testcase_materialization import (
    MissingCarriedCase as MissingCarriedCase,
)
from shared.services.testcase_materialization import (
    materialize as materialize,
)
from shared.services.testcase_pending_ops import CaseContent, PendingTestCaseOps


class CaseOrigin(StrEnum):
    """Where one desired case's content comes from."""

    CARRIED = "carried"
    REPLACED = "replaced"
    ADDED = "added"


@dataclass(frozen=True, slots=True)
class CurrentCase:
    """One test case as the problem currently stores it.

    Attributes:
        id: The row's primary key.
        ordinal: Its 1-based position, which is also its filename stem.
        is_sample: Whether contestants currently see it.
    """

    id: str
    ordinal: int
    is_sample: bool


@dataclass(frozen=True, slots=True)
class DesiredCase:
    """One case in the Save's final list.

    Attributes:
        origin: Whether the content is carried from the current directory,
            replaced by an upload, or entirely new.
        ordinal: The final 1-based position.
        source_id: The existing row this case belongs to, or ``None`` when the
            Save creates it.
        source_ordinal: Where the content currently lives, for a carried or
            replaced case.
        content: The new content, for a replaced or added case.
        is_sample: The final sample flag.
        explanation: The explanation to store, when this case sets one.
        set_explanation: Whether ``explanation`` replaces the stored value. A
            replacement archive with no ``explanation.txt`` leaves the author's
            existing text alone rather than erasing it.
    """

    origin: CaseOrigin
    ordinal: int
    source_id: str | None
    source_ordinal: int | None
    content: CaseContent | None
    is_sample: bool
    explanation: str | None = None
    set_explanation: bool = False


def build_desired_cases(
    current: Sequence[CurrentCase],
    ops: PendingTestCaseOps,
    *,
    interactive: bool,
) -> list[DesiredCase]:
    """Decide the Save's final test-case list.

    A replace-all archive discards the current list outright; otherwise the
    surviving cases keep their relative order, replacements happen in place, and
    additions are appended. Ordinals are renumbered contiguously either way, so
    removing case 2 of 3 leaves cases 1 and 2, never a gap.

    Args:
        current: The problem's cases, in ordinal order.
        ops: The parsed operations.
        interactive: Whether the problem's stored strategy is interactive, in
            which case every case is secret and carries no expected output.

    Returns:
        list[DesiredCase]: The final list, in final order.
    """
    supplied = [
        *((f"Added test case {index}", case) for index, case in enumerate(ops.added, start=1)),
        *((f"Test case {case_id}", case) for case_id, case in ops.replacements.items()),
        *((f"Archive test case {index}", case) for index, case in enumerate(ops.bulk_cases or (), start=1)),
    ]
    for identity, supplied_case in supplied:
        if errors := supplied_case.explanation_errors:
            identity = supplied_case.explanation_source or identity
            raise PendingOpsError(f"{identity}: {'; '.join(errors)}")

    if ops.bulk_cases is not None:
        return [
            DesiredCase(
                origin=CaseOrigin.ADDED,
                ordinal=position,
                source_id=None,
                source_ordinal=None,
                content=case,
                is_sample=not interactive and case.is_sample,
                explanation=case.explanation,
                set_explanation=True,
            )
            for position, case in enumerate(ops.bulk_cases, start=1)
        ]

    desired: list[DesiredCase] = []
    position = 0
    for case in _in_desired_order(current, ops.order):
        if case.id in ops.removals:
            continue
        position += 1
        is_sample = case.is_sample if not interactive else False
        if case.id in ops.sample_toggles:
            is_sample = not is_sample
        replacement = ops.replacements.get(case.id)
        if replacement is None:
            desired.append(
                DesiredCase(
                    origin=CaseOrigin.CARRIED,
                    ordinal=position,
                    source_id=case.id,
                    source_ordinal=case.ordinal,
                    content=None,
                    is_sample=is_sample,
                )
            )
            continue
        # A replacement that states its metadata (an inline edit) decides both
        # fields, including clearing the explanation; one that does not (a ZIP,
        # which carries neither a sample flag nor a required explanation) leaves
        # what the row holds.
        if replacement.states_metadata:
            is_sample = replacement.is_sample and not interactive
        if replacement.sample_override is not None:
            is_sample = replacement.sample_override and not interactive
        desired.append(
            DesiredCase(
                origin=CaseOrigin.REPLACED,
                ordinal=position,
                source_id=case.id,
                source_ordinal=case.ordinal,
                content=replacement,
                is_sample=is_sample,
                explanation=replacement.explanation,
                set_explanation=replacement.states_metadata or replacement.explanation is not None,
            )
        )

    for added in ops.added:
        position += 1
        desired.append(
            DesiredCase(
                origin=CaseOrigin.ADDED,
                ordinal=position,
                source_id=None,
                source_ordinal=None,
                content=added,
                is_sample=not interactive and added.is_sample,
                explanation=added.explanation,
                set_explanation=True,
            )
        )
    return desired


def _in_desired_order(current: Sequence[CurrentCase], order: tuple[str, ...] | None) -> list[CurrentCase]:
    """Return the current cases in the order the plan wants them.

    An id in ``order`` that names no current case is ignored, and a current case
    the order forgot keeps its place at the end: the plan describes what the
    author asked for, and a stale page must not be able to make a case vanish by
    omission.

    Args:
        current: The problem's cases.
        order: The requested id sequence, or ``None`` to keep stored order.

    Returns:
        list[CurrentCase]: The cases in final relative order.
    """
    by_ordinal = sorted(current, key=lambda item: item.ordinal)
    if order is None:
        return by_ordinal
    known = {case.id: case for case in by_ordinal}
    ordered = [known[case_id] for case_id in order if case_id in known]
    claimed = {case.id for case in ordered}
    ordered.extend(case for case in by_ordinal if case.id not in claimed)
    return ordered
