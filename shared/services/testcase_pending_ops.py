#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""What one test-case action asks for, as data the planner can apply.

Every action on the judgment-data pages -- replace this case, delete that one,
add these, reorder them, replace them all -- is expressed as a
:class:`PendingTestCaseOps` with exactly one field set, and applied immediately.
The type is shared so the planner
(:mod:`shared.services.testcase_save_plan`) has one shape to consume rather than
one per endpoint.

It briefly described something larger: a single Save that carried every mutation
at once, with a form parser, an uploads reader and rules refusing contradictory
combinations. Separate pages retired all of that -- with one action per request
there is nothing to combine -- and what remains is the description itself plus
the one parser still needed, for the rows an author types inline before saving
them.

Nothing here is decided from validator presence. The problem's stored
:class:`~shared.enumerations.ProblemValidatorType` decides whether a case needs
expected output or may be a sample, so a problem whose validator source was
removed still behaves as the interactive problem it is.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from shared.problem_statement_markdown import validate_explanation_content
from shared.services.problem_package.testcase_archive import ParsedTestCases
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy
from shared.tc_zip import SingleTestCase, inline_oversized_side


@dataclass(frozen=True, slots=True)
class CaseContent:
    """One test case's content, however it reached the Save.

    Attributes:
        input_bytes: The case input.
        output_bytes: The expected output, or ``None`` for an interactive case,
            which has none, or a secret checker case.
        explanation: Author explanation, or ``None``.
        is_sample: Whether contestants see it. Always ``False`` for an
            interactive problem, whose examples are sample interactions.
        explanation_source: Original field identity used in policy errors.
        states_metadata: Whether ``is_sample`` and ``explanation`` were *stated*
            by whoever submitted this content, rather than merely accompanying
            it. An inline edit form states both -- it shows the checkbox and the
            explanation box, so clearing either is a decision -- while a
            single-case ZIP carries content only: it has no sample flag, and an
            archive without ``explanation.txt`` must leave the author's text
            alone rather than erase it. A replacement that does not state them
            keeps what the row already holds.
        carry_reference_output: Reuse the existing private reference under the problem lock.
        carry_input: Reuse the existing input under the same lock.
        reference_bytes: A private checker reference to write, or ``None`` when absent.
        carry_output: Reuse the existing output if the final case needs one.
        sample_override: Explicit sample change that leaves the explanation alone.
    """

    input_bytes: bytes
    output_bytes: bytes | None
    explanation: str | None = None
    is_sample: bool = False
    states_metadata: bool = False
    carry_reference_output: bool = False
    carry_input: bool = False
    reference_bytes: bytes | None = None
    carry_output: bool = False
    sample_override: bool | None = None
    explanation_source: str = field(default="", compare=False)
    _explanation_errors: tuple[str, ...] | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def explanation_errors(self) -> tuple[str, ...]:
        """Check immutable source once, shared by form feedback and the save gate."""
        if self._explanation_errors is None:
            errors = tuple(validate_explanation_content(self.explanation)) if self.explanation else ()
            object.__setattr__(self, "_explanation_errors", errors)
        assert self._explanation_errors is not None
        return self._explanation_errors


@dataclass(frozen=True, slots=True)
class PendingTestCaseOps:
    """Everything one Save changes about a problem's test cases.

    Attributes:
        removals: Ids of existing cases to delete.
        sample_toggles: Ids of existing cases whose sample flag flips.
        added: New cases, from inline rows and single-case archives, in order.
        replacements: ``{test_case_id: replacement content}``.
        bulk_cases: The complete replacement set from a replace-all archive, or
            ``None`` when the Save carries none. An *empty tuple* is a legitimate
            "replace everything with nothing" and is distinct from ``None``.
        order: The ids of every surviving case, in the order they should end up,
            or ``None`` to keep the stored order. This is how a drag-reorder
            reaches the staged swap: permuting files is a filesystem change like
            any other, and doing it outside the swap was the one action that wrote
            before it committed.
    """

    removals: frozenset[str] = frozenset()
    sample_toggles: frozenset[str] = frozenset()
    added: tuple[CaseContent, ...] = ()
    replacements: Mapping[str, CaseContent] = field(default_factory=dict)
    bulk_cases: tuple[CaseContent, ...] | None = None
    order: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class SubmittedCaseRow:
    """One inline add-row retained after a rejected submission.

    Attributes:
        index: Stable form-field suffix used by the browser row.
        input_text: Submitted input text, unchanged for re-rendering.
        output_text: Submitted expected output, unchanged for re-rendering.
        explanation: Submitted explanation, unchanged for re-rendering.
        is_sample: Whether the submitted row was marked as a sample.
        error: Actionable validation error for this row, when present.
        error_field: Which textarea receives invalid styling and focus.
    """

    index: int
    input_text: str
    output_text: str
    explanation: str
    is_sample: bool
    input_supplied: bool = True
    output_supplied: bool = True
    error: str = ""
    error_field: Literal["", "input", "output", "explanation"] = ""

    @property
    def has_content(self) -> bool:
        """Return whether the row describes a case rather than an empty draft."""
        return bool(self.input_text or self.output_text or self.explanation.strip())

    def to_content(self, *, output_policy: TestCaseOutputPolicy) -> CaseContent:
        """Convert the submitted text to the planner's content shape.

        Standard cases and checker samples carry typed output. Inline rows
        do not author private references.
        """
        return CaseContent(
            input_bytes=self.input_text.encode(),
            output_bytes=_typed_output(
                self.output_text if self.output_supplied else None, self.is_sample, output_policy
            ),
            explanation=self.explanation.strip() or None,
            explanation_source=f"tc_explanation_{self.index}",
            is_sample=output_policy is not TestCaseOutputPolicy.IGNORED and self.is_sample,
        )


def inline_edit_content(
    *,
    input_text: str,
    output_text: str | None,
    explanation: str,
    is_sample: bool,
    output_policy: TestCaseOutputPolicy,
) -> CaseContent:
    """Build the replacement an existing case's inline edit form states.

    The form states the sample flag and explanation, so both are decisions. The
    output follows the strategy: a standard case takes the typed text, an
    interactive case has none, and a checker case keeps its current reference
    output untouched -- the form does not edit it, and it is carried inside the
    locked staging step (``carry_reference_output``), never read here.

    Args:
        input_text: The typed input.
        output_text: Typed output for a standard case or checker sample.
        explanation: The typed explanation.
        is_sample: Whether the sample box was ticked.
        output_policy: The problem's output policy.

    Returns:
        CaseContent: The replacement content.
    """
    checker = output_policy is TestCaseOutputPolicy.OPTIONAL
    return CaseContent(
        input_bytes=input_text.encode(),
        output_bytes=_typed_output(output_text, is_sample, output_policy),
        explanation=explanation.strip() or None,
        is_sample=output_policy is not TestCaseOutputPolicy.IGNORED and is_sample,
        states_metadata=True,
        carry_reference_output=checker,
    )


def _typed_output(text: str | None, sample: bool, policy: TestCaseOutputPolicy) -> bytes | None:
    """Keep typed output only for standard cases and checker samples."""
    if policy is TestCaseOutputPolicy.REQUIRED:
        return (text or "").encode()
    if policy is TestCaseOutputPolicy.OPTIONAL and sample and text is not None:
        return text.encode()
    return None


def sample_output_change_content(output_bytes: bytes, *, make_sample: bool = False) -> CaseContent:
    """Replace the sample output while carrying the input and private reference."""
    return CaseContent(
        input_bytes=b"",
        output_bytes=output_bytes,
        carry_input=True,
        carry_reference_output=True,
        sample_override=True if make_sample else None,
    )


def reference_change_content(reference_bytes: bytes | None) -> CaseContent:
    """Replace or remove the private reference while carrying public files."""
    return CaseContent(
        input_bytes=b"", output_bytes=None, reference_bytes=reference_bytes, carry_input=True, carry_output=True
    )


def case_content_from_single_archive(
    single: SingleTestCase,
    *,
    interactive: bool,
    is_sample: bool = False,
) -> CaseContent:
    """Adapt one parsed single-case archive to the planner's content shape."""
    return CaseContent(
        input_bytes=single.input_bytes,
        output_bytes=None if interactive else single.output_bytes,
        reference_bytes=None if interactive else single.reference_bytes,
        explanation=single.explanation,
        is_sample=is_sample and not interactive,
    )


def case_contents_from_bulk_archive(parsed: ParsedTestCases, *, interactive: bool) -> tuple[CaseContent, ...]:
    """Adapt a parsed bulk archive to ordered planner content."""
    return tuple(
        CaseContent(
            input_bytes=input_bytes,
            output_bytes=None if interactive else output_bytes,
            reference_bytes=None if interactive else parsed.references.get(source_ordinal),
            explanation=parsed.explanations.get(source_ordinal),
        )
        for source_ordinal, (input_bytes, output_bytes) in sorted(parsed.pairs.items())
    )


def _inline_indices(form: Mapping[str, Any]) -> list[int]:
    """Return the sorted indices of the inline add-rows present in ``form``."""
    return sorted(
        {
            int(key.rsplit("_", 1)[1])
            for key in form
            if key.startswith(("tc_in_", "tc_out_", "tc_explanation_", "tc_is_sample_"))
            and key.rsplit("_", 1)[1].isdigit()
        }
    )


def submitted_case_rows(form: Mapping[str, Any]) -> tuple[SubmittedCaseRow, ...]:
    """Return every submitted inline row, including blank drafts.

    Retaining blank rows matters after a rejected request: the browser created
    the row because the author intended to fill it, and silently removing it
    makes the error response look like the form was never submitted.
    """
    return tuple(
        SubmittedCaseRow(
            index=index,
            input_text=str(form.get(f"tc_in_{index}", "")),
            output_text=str(form.get(f"tc_out_{index}", "")),
            explanation=str(form.get(f"tc_explanation_{index}", "")),
            is_sample=bool(form.get(f"tc_is_sample_{index}")),
            input_supplied=f"tc_in_{index}" in form,
            output_supplied=f"tc_out_{index}" in form,
        )
        for index in _inline_indices(form)
    )


def first_oversized_submitted_case(
    rows: tuple[SubmittedCaseRow, ...],
    *,
    output_policy: TestCaseOutputPolicy,
) -> tuple[int, Literal["input", "output"]] | None:
    """Return the first row and normalized side over the inline-edit limit."""
    for row in rows:
        if not (row.has_content or (output_policy is TestCaseOutputPolicy.OPTIONAL and row.is_sample)):
            continue
        content = row.to_content(output_policy=output_policy)
        oversized = inline_oversized_side(content.input_bytes, content.output_bytes)
        if oversized is not None:
            return row.index, oversized
    return None


def parse_inline_added_cases(
    form: Mapping[str, Any], *, output_policy: TestCaseOutputPolicy
) -> tuple[CaseContent, ...]:
    """Return the filled inline rows as case content, in submission order.

    The judgment-data pages' own Save is the only thing that collects typed rows:
    everything else on those pages posts immediately.
    """
    return tuple(row.to_content(output_policy=output_policy) for row in submitted_case_rows(form) if row.has_content)


def validate_submitted_case_rows(rows: tuple[SubmittedCaseRow, ...]) -> tuple[SubmittedCaseRow, ...]:
    """Attach field errors without changing any submitted source or sparse index."""
    return _validate_case_submission(rows, output_policy=TestCaseOutputPolicy.REQUIRED)[0]


def parse_inline_case_submission(
    form: Mapping[str, Any], *, output_policy: TestCaseOutputPolicy
) -> tuple[tuple[SubmittedCaseRow, ...], tuple[CaseContent, ...]]:
    """Return form echo and checked case objects reused by the authoritative save gate."""
    return _validate_case_submission(submitted_case_rows(form), output_policy=output_policy)


def _validate_case_submission(
    rows: tuple[SubmittedCaseRow, ...], *, output_policy: TestCaseOutputPolicy
) -> tuple[tuple[SubmittedCaseRow, ...], tuple[CaseContent, ...]]:
    """Check each case once while preserving its sparse field identity for feedback."""
    result = []
    contents = []
    checker = output_policy is TestCaseOutputPolicy.OPTIONAL
    for row in rows:
        if row.has_content or (checker and row.is_sample):
            content = row.to_content(output_policy=output_policy)
            if checker and not row.input_supplied:
                row = replace(row, error="Provide input for this test case.", error_field="input")
            elif checker and not row.is_sample and row.output_text and not row.input_text:
                row = replace(row, error="Provide input or mark this case as a sample.", error_field="input")
            elif checker and row.is_sample and not row.output_supplied:
                row = replace(row, error="Provide output for this sample.", error_field="output")
            elif row.explanation.strip() and not (row.input_text or row.output_text or row.is_sample):
                row = replace(row, error="Provide input for this test case.", error_field="input")
            elif errors := content.explanation_errors:
                row = replace(row, error="; ".join(errors), error_field="explanation")
            contents.append(content)
        result.append(row)
    return tuple(result), tuple(contents)
