#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Consistent owner edit-form reads resolved by stable ``tc_id`` under the problem lock.

An editor form saves against ``tc_id``. Reading its editable input/output and
reference preview by ordinal outside the problem lock lets a concurrent reorder
load another case's files into a form that saves back to the original ``tc_id``.
This helper resolves the case metadata, sizes, inline text, and checker
reference preview together under :func:`locked_problem_connection`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import anyio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ProblemValidatorType
from shared.services.locked_testcase_reads import (
    Recheck,
    TestCaseNotPublic,
    locked_problem_connection,
    tables_for_domain,
)
from shared.services.problem_package.promotion import ImportDomain
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy, output_policy_for
from shared.services.testcase_files import read_testcase_full, read_testcase_sizes
from shared.services.testcase_text_preview import TextPreview, read_testcase_text_preview
from shared.tc_zip import MAX_INLINE_TESTCASE_BYTES


@dataclass(frozen=True, slots=True)
class LockedTestCaseEditData:
    """Coherent metadata, inline text, and reference preview for one edit form.

    Attributes:
        id: Stable test-case primary key.
        ordinal: 1-based ordinal resolved under the lock.
        is_sample: Whether the case is a public sample.
        explanation: Optional Markdown explanation.
        input_size_bytes: Input size in bytes.
        output_size_bytes: Output size in bytes (0 when absent).
        offline: Whether the case exceeds the inline-edit size limit.
        validator_type: Problem validation strategy read under the lock.
        input_content: Full decoded input text when loaded inline, else ``""``.
        output_content: Full decoded output text when loaded inline, else ``""``.
        reference_preview: Bounded checker reference preview, or ``None`` for
            non-checker problems.
    """

    id: str
    ordinal: int
    is_sample: bool
    explanation: str | None
    input_size_bytes: int
    output_size_bytes: int
    offline: bool
    validator_type: ProblemValidatorType
    input_content: str
    output_content: str
    reference_preview: TextPreview | None


async def load_locked_testcase_edit_data(
    session: AsyncSession,
    *,
    domain: ImportDomain,
    problem_id: str,
    tc_id: str,
    testcase_dir: Path,
    load_inline_content: bool,
    recheck: Recheck | None = None,
) -> LockedTestCaseEditData:
    """Load one test case's edit-form data by stable ``tc_id`` under the problem lock.

    Args:
        session: Caller's active async database session.
        domain: ``"contest"`` or ``"arena"``.
        problem_id: Owning problem primary key.
        tc_id: Stable test-case primary key.
        testcase_dir: Domain-specific test-case root.
        load_inline_content: Whether to read ``.in``/``.out`` text when the case
            fits inline (``False`` when echoing a rejected form submission).
        recheck: Optional under-lock access recheck; refuses by raising.

    Returns:
        LockedTestCaseEditData: Coherent metadata, sizes, inline text, and
        checker reference preview.

    Raises:
        TestCaseNotPublic: If the problem or test case does not exist.
        TestCaseReadUnavailable: If the lock timed out or an edit journal fences
            the problem's directory.
    """
    _, case_table = tables_for_domain(domain)
    async with locked_problem_connection(
        session,
        domain=domain,
        problem_id=problem_id,
        testcase_dir=testcase_dir,
        recheck=recheck,
    ) as (conn, locked_row):
        row = (
            await conn.execute(
                select(
                    case_table.c.ordinal,
                    case_table.c.is_sample,
                    case_table.c.explanation,
                    case_table.c.input_size_bytes,
                    case_table.c.output_size_bytes,
                ).where(
                    case_table.c.problem_id == problem_id,
                    case_table.c.id == tc_id,
                )
            )
        ).one_or_none()
        if row is None:
            raise TestCaseNotPublic(tc_id)

        ordinal = int(row.ordinal)
        in_size = int(row.input_size_bytes or 0)
        out_size = int(row.output_size_bytes or 0)
        output_required = output_policy_for(locked_row.validator_type) is TestCaseOutputPolicy.REQUIRED
        if row.input_size_bytes is None or (row.output_size_bytes is None and output_required):
            disk_in_size, disk_out_size = await anyio.to_thread.run_sync(
                read_testcase_sizes, problem_id, ordinal, testcase_dir
            )
            in_size = disk_in_size
            out_size = disk_out_size or 0

        offline = in_size > MAX_INLINE_TESTCASE_BYTES or out_size > MAX_INLINE_TESTCASE_BYTES
        input_content = ""
        output_content = ""
        if load_inline_content and not offline:
            input_content, output_content = await anyio.to_thread.run_sync(
                read_testcase_full, problem_id, ordinal, testcase_dir
            )

        reference_preview: TextPreview | None = None
        if locked_row.validator_type is ProblemValidatorType.OUTPUT_CHECKER:
            reference_preview = await anyio.to_thread.run_sync(
                read_testcase_text_preview, problem_id, ordinal, "ref", testcase_dir
            )

        return LockedTestCaseEditData(
            id=tc_id,
            ordinal=ordinal,
            is_sample=bool(row.is_sample),
            explanation=row.explanation,
            input_size_bytes=in_size,
            output_size_bytes=out_size,
            offline=offline,
            validator_type=locked_row.validator_type,
            input_content=input_content,
            output_content=output_content,
            reference_preview=reference_preview,
        )
