#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Full text of a problem's public samples, for its page and its print views.

Public samples read only the input and sample output. Missing files on
checker samples fail the read because both files are required.

:func:`load_locked_public_samples` decides visibility and reads sample files
under :func:`shared.services.locked_testcase_reads.locked_problem_connection`,
so a concurrent editor reorder or replacement can never expose a secret file.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

import anyio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ProblemValidatorType
from shared.services.locked_testcase_reads import Recheck, locked_problem_connection, tables_for_domain
from shared.services.problem_package.promotion import ImportDomain
from shared.services.testcase_files import get_testcase_path

#: ``(ordinal, input, output or None, explanation)`` of one sample, full text.
type SampleText = tuple[int, str, str | None, str | None]


@dataclass(frozen=True, slots=True)
class LockedPublicSamples:
    """Public sample texts (and optional Web statement) read under the problem lock.

    Attributes:
        validator_type: The problem's validation strategy read under the lock.
        samples: Public sample texts in ordinal order (empty for interactive problems).
        statement_kind: ``"md"``, ``"pdf"``, or ``"none"`` when ``statement_dir``
            was supplied to :func:`load_locked_public_samples`.
        statement_md: Markdown statement text read under the lock when
            ``statement_kind == "md"``.
        statement_pdf_path: Active PDF statement path resolved under the lock
            when ``statement_kind == "pdf"``.
    """

    validator_type: ProblemValidatorType
    samples: list[SampleText]
    statement_kind: Literal["none", "md", "pdf"] = "none"
    statement_md: str = ""
    statement_pdf_path: Path | None = None


def read_sample_text(problem_id: str, ordinal: int, testcase_dir: Path, *, checker: bool) -> tuple[str, str]:
    """Read one public sample's full input and output.

    Args:
        problem_id: The problem.
        ordinal: The sample's 1-based ordinal.
        testcase_dir: The domain's test-case root.
        checker: Whether the problem is an output checker.

    Returns:
        tuple[str, str]: The public input and sample output text.
    """
    try:
        input_text = get_testcase_path(problem_id, ordinal, "in", testcase_dir).read_bytes().decode("utf-8", "replace")
    except FileNotFoundError:
        if checker:
            raise
        input_text = ""
    try:
        output_text = (
            get_testcase_path(problem_id, ordinal, "out", testcase_dir).read_bytes().decode("utf-8", "replace")
        )
    except FileNotFoundError:
        if checker:
            raise
        output_text = ""
    return input_text, output_text


async def load_sample_texts(
    problem_id: str,
    samples: Sequence[tuple[int, str | None]],
    testcase_dir: Path,
    *,
    checker: bool,
) -> list[SampleText]:
    """Read every public sample's full text off the event loop.

    Args:
        problem_id: The problem.
        samples: ``(ordinal, explanation)`` of each public sample, in display order.
        testcase_dir: The domain's test-case root.
        checker: Whether the problem is an output checker.

    Returns:
        list[SampleText]: One entry per sample, in the given order.
    """
    texts: list[SampleText] = []
    for ordinal, explanation in samples:
        input_text, output_text = await anyio.to_thread.run_sync(
            partial(read_sample_text, problem_id, ordinal, testcase_dir, checker=checker)
        )
        texts.append((ordinal, input_text, output_text, explanation))
    return texts


def _read_web_statement(problem_id: str, statement_dir: Path) -> tuple[Literal["none", "md", "pdf"], str, Path | None]:
    """Resolve and read the active Web statement file while holding the problem lock."""
    md_path = statement_dir / f"{problem_id}-statement.md"
    if md_path.exists():
        return "md", md_path.read_text(encoding="utf-8"), None
    pdf_path = statement_dir / f"{problem_id}-statement.pdf"
    if pdf_path.exists():
        return "pdf", "", pdf_path
    return "none", "", None


async def load_locked_public_samples(
    session: AsyncSession,
    *,
    domain: ImportDomain,
    problem_id: str,
    testcase_dir: Path,
    recheck: Recheck | None = None,
    statement_dir: Path | None = None,
) -> LockedPublicSamples:
    """Decide public sample membership and read sample files under the problem lock.

    Re-selects ``is_sample`` cases with a fresh Core query on the locked
    connection behind the edit-journal fence, reads the sample files (and, when
    ``statement_dir`` is given, the active Web statement) while holding
    ``FOR KEY SHARE``, and releases the lock via savepoint rollback without
    rolling back ``session`` or expiring its loaded ORM objects.

    Args:
        session: Caller's active async database session.
        domain: ``"contest"`` or ``"arena"``.
        problem_id: Problem primary key.
        testcase_dir: Domain-specific test-case root.
        recheck: Optional under-lock access check; refuses by raising.
        statement_dir: Optional Web statement directory to capture under the
            same lock (preventing Markdown-to-PDF format races).

    Returns:
        LockedPublicSamples: The locked strategy, public sample texts, and
        optional statement snapshot.

    Raises:
        TestCaseNotPublic: If the problem row does not exist or ``recheck`` refuses.
        TestCaseReadUnavailable: If the lock timed out or an edit journal fences
            the problem's directory.
        FileNotFoundError: If a checker sample's required ``.in`` or ``.out`` is absent.
    """
    _, case_table = tables_for_domain(domain)
    async with locked_problem_connection(
        session,
        domain=domain,
        problem_id=problem_id,
        testcase_dir=testcase_dir,
        recheck=recheck,
    ) as (conn, locked_row):
        stmt_kind: Literal["none", "md", "pdf"] = "none"
        stmt_md = ""
        stmt_pdf: Path | None = None
        if statement_dir is not None:
            stmt_kind, stmt_md, stmt_pdf = await anyio.to_thread.run_sync(
                _read_web_statement, problem_id, statement_dir
            )
        if locked_row.validator_type is ProblemValidatorType.INTERACTIVE:
            return LockedPublicSamples(
                validator_type=locked_row.validator_type,
                samples=[],
                statement_kind=stmt_kind,
                statement_md=stmt_md,
                statement_pdf_path=stmt_pdf,
            )
        rows = (
            await conn.execute(
                select(case_table.c.ordinal, case_table.c.explanation)
                .where(case_table.c.problem_id == problem_id, case_table.c.is_sample.is_(True))
                .order_by(case_table.c.ordinal)
            )
        ).all()
        samples = [(int(row.ordinal), row.explanation) for row in rows]
        texts = await load_sample_texts(
            problem_id,
            samples,
            testcase_dir,
            checker=locked_row.validator_type is ProblemValidatorType.OUTPUT_CHECKER,
        )
        return LockedPublicSamples(
            validator_type=locked_row.validator_type,
            samples=texts,
            statement_kind=stmt_kind,
            statement_md=stmt_md,
            statement_pdf_path=stmt_pdf,
        )
