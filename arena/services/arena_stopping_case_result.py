#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Load the case an Arena judgment stopped on, with its expected-output diff.

Standard judgments store only that case; an output-checker judgment stores every
executed case (#381). Readers want the stopping case either way: the one result
that is not AC -- a failing verdict, or a case whose checker failed internally (no
verdict). Traversal stops there, so at most one such row exists per judgment, and
an all-AC judgment has none.

The row keeps the case's ordinal in the snapshot the judgment ran, so a case
moved or deleted since then never re-labels it (#14). The expected-output diff is
built only for a WA or PE on a problem that compares against an expected output
(an output-checker problem's ``.out`` is an opaque reference, not an answer), and
only from files provably identical to the ones the judgment saw: the judgment's
``test_data_generation`` must still equal the problem's ``artifact_generation``,
read under the lock the judge's own snapshot takes and behind the same
edit-journal fence, and the case must still exist at the same ordinal. Anything
less shows a note instead of a diff that would compare against data the judgment
never saw: :class:`DiffWithheld` tells an edit since the judgment from a check
that could not be made during this request (a lock that does not come in time, a
publication in flight, an unreadable file). A page that renders several results
shares one :class:`ExpectedOutputGuard`, so it takes the problem lock once.

Shared by the submission detail page and teacher batch feedback.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from typing import Any

import anyio
from sqlalchemy import Row, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings as arena_settings
from arena.services.output_diff import (
    EXPECTED_PREFIX_BYTES,
    OUTPUT_MISMATCH_VERDICTS,
    OutputComparison,
    build_output_comparison,
)
from shared.db_schema.arena import (
    arena_problems,
    arena_submission_judgments,
    arena_submission_test_results,
    arena_test_cases,
)
from shared.enumerations import ProblemValidatorType, Verdict
from shared.services.problem_package.journal import journal_root_for
from shared.services.problem_package.publication_fence import unresolved_publication
from shared.services.testcase_files import read_testcase_output_prefix
from shared.signal_names import describe_signal

logger = logging.getLogger(__name__)

#: How long a page waits for an editor Save holding the problem row before it
#: gives up on the diff. The Save holds the row only while it promotes and commits.
PROBLEM_LOCK_TIMEOUT_MS = 3000

#: PostgreSQL ``lock_not_available``, raised when ``lock_timeout`` expires.
_LOCK_NOT_AVAILABLE = "55P03"


def _is_lock_timeout(exc: DBAPIError) -> bool:
    """Report whether a driver error is an expired ``lock_timeout``."""
    code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
    return code == _LOCK_NOT_AVAILABLE


class DiffWithheld(StrEnum):
    """Why a WA/PE that would get an expected-output diff shows none.

    Attributes:
        CHANGED: The published test data cannot be verified as the data the
            judgment ran -- the problem was republished since (even by an edit
            that left this case alone), the case is gone or moved, or the
            judgment records no snapshot. Only a rejudgment can compare it again.
        UNAVAILABLE: The data could not be checked or read right now -- an editor
            Save held the problem past the lock timeout, a publication is still
            unresolved, or the file could not be read.
    """

    CHANGED = "changed"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class StoppingCaseResult:
    """The stopping case of one judgment, ready to render.

    Attributes:
        verdict: Verdict string, or ``None`` when the checker failed internally.
        stdout_excerpt: Truncated contestant stdout, or ``None``.
        output_diff: Side-by-side comparison with the expected output, built only
            for WA/PE on a problem with expected outputs whose test data is
            unchanged since the judgment.
        is_sample: Whether the case is a public sample; ``False`` once the case
            has been deleted, so a vanished case is treated as secret.
        test_case_ordinal: 1-based ordinal of the case in the judgment's snapshot.
        stderr_excerpt: Truncated contestant stderr, or ``None``.
        exit_signal_description: Human-readable fatal signal, or ``None``.
        internal_failure: The output checker failed internally on this case.
        diff_withheld: Why a diff that was due is missing, or ``None``.
    """

    verdict: str | None
    stdout_excerpt: str | None
    output_diff: OutputComparison | None
    is_sample: bool
    test_case_ordinal: int
    stderr_excerpt: str | None
    exit_signal_description: str | None
    internal_failure: bool
    diff_withheld: DiffWithheld | None = None

    @property
    def test_data_changed(self) -> bool:
        """The judgment ran test data other than what is published now."""
        return self.diff_withheld is DiffWithheld.CHANGED

    @property
    def diff_unavailable(self) -> bool:
        """The diff could not be checked or read during this request."""
        return self.diff_withheld is DiffWithheld.UNAVAILABLE


@dataclass
class ExpectedOutputGuard:
    """Checks a problem's published test data once per request, however many results it renders.

    Teacher batch feedback renders one stopping case per student. Sharing one
    guard means one lock attempt per problem: after it succeeds the request
    already holds the row, and after it times out -- or finds a publication
    unresolved -- every later result reuses that outcome instead of waiting again.
    The lock lives until the request's transaction ends, so a guard must not
    outlive that transaction.
    """

    _generations: dict[str, int | None] = field(default_factory=dict)

    async def readable_generation(self, session: AsyncSession, problem_id: str) -> int | None:
        """Return the generation whose files may be read now, or ``None`` when none can be."""
        if problem_id not in self._generations:
            self._generations[problem_id] = await _readable_generation(session, problem_id)
        return self._generations[problem_id]


async def _readable_generation(session: AsyncSession, problem_id: str) -> int | None:
    """Return the problem's ``artifact_generation`` while its files are settled, else ``None``.

    ``FOR KEY SHARE`` is the lock the judge's snapshot takes: it waits out an
    editor Save, which holds ``FOR UPDATE`` from before it promotes the directory
    until it commits, and keeps a new Save from promoting until this request's
    transaction ends. It runs in the request's own session -- no second pool
    connection -- inside a savepoint, so a lock timeout leaves the request's
    transaction usable, and the request's own ``lock_timeout`` is restored after
    the lock statement. The lock is kept until that transaction ends, which delays
    an editor Save by at most the rest of one page render. With the row held, an
    edit journal left by a crashed Save still fences the files (D9).
    """
    is_postgresql = session.get_bind().dialect.name == "postgresql"
    try:
        async with session.begin_nested():
            previous = None
            if is_postgresql:
                previous = await session.scalar(text("SELECT current_setting('lock_timeout')"))
                await _set_lock_timeout(session, f"{PROBLEM_LOCK_TIMEOUT_MS}ms")
            generation = await session.scalar(
                select(arena_problems.c.artifact_generation)
                .where(arena_problems.c.id == problem_id)
                .with_for_update(read=True, key_share=True)
            )
            if previous is not None:
                await _set_lock_timeout(session, previous)
    except DBAPIError as exc:
        if not _is_lock_timeout(exc):
            raise
        logger.info("Expected-output diff of problem %s withheld: its row stayed locked", problem_id)
        return None
    if generation is None:
        return None
    journal_root = journal_root_for(arena_settings.PROBLEM_TESTCASE_DIR)
    if await anyio.to_thread.run_sync(unresolved_publication, journal_root, problem_id) is not None:
        logger.info("Expected-output diff of problem %s withheld: a publication is unresolved", problem_id)
        return None
    return int(generation)


async def _set_lock_timeout(session: AsyncSession, value: str) -> None:
    """Set ``lock_timeout`` for the rest of the current transaction."""
    await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": value})


async def _expected_output_diff(
    session: AsyncSession,
    guard: ExpectedOutputGuard,
    *,
    problem_id: str,
    row: Row[Any],
) -> OutputComparison | DiffWithheld:
    """Build the diff only from the files the judgment saw, or say why it cannot be."""
    if row.test_data_generation is None or row.live_ordinal != row.test_case_ordinal:
        # No recorded snapshot, or the case was deleted or moved since.
        return DiffWithheld.CHANGED
    current = await guard.readable_generation(session, problem_id)
    if current is None:
        return DiffWithheld.UNAVAILABLE
    if current != row.test_data_generation:
        return DiffWithheld.CHANGED
    try:
        # Only a bounded prefix of the expected output ever leaves the disk. A
        # missing file is a failed read, never an empty expected output.
        expected_prefix, expected_cut = await anyio.to_thread.run_sync(
            partial(
                read_testcase_output_prefix,
                problem_id,
                row.test_case_ordinal,
                arena_settings.PROBLEM_TESTCASE_DIR,
                EXPECTED_PREFIX_BYTES,
                missing_ok=False,
            )
        )
    except OSError:
        logger.warning(
            "Expected output of problem %s case %d unreadable", problem_id, row.test_case_ordinal, exc_info=True
        )
        return DiffWithheld.UNAVAILABLE
    return build_output_comparison(row.stdout_excerpt, expected_prefix, expected_cut=expected_cut)


async def load_stopping_case_result(
    session: AsyncSession,
    *,
    judgment_id: str,
    problem_id: str,
    guard: ExpectedOutputGuard | None = None,
) -> StoppingCaseResult | None:
    """Return the judgment's stopping case, or ``None`` when it has none.

    Args:
        session: Open Arena session.
        judgment_id: The judgment shown.
        problem_id: Its problem, whose test-case directory holds the expected output.
        guard: The request's guard, shared by every result a page renders; a
            fresh one when the page renders a single result.

    Returns:
        StoppingCaseResult | None: The case, or ``None`` for an all-AC judgment
        or one without results.
    """
    results = arena_submission_test_results
    row = (
        await session.execute(
            select(
                results.c.verdict,
                results.c.stdout_excerpt,
                results.c.stderr_excerpt,
                results.c.exit_signal,
                results.c.internal_failure,
                results.c.test_case_ordinal,
                arena_test_cases.c.is_sample,
                arena_test_cases.c.ordinal.label("live_ordinal"),
                arena_submission_judgments.c.test_data_generation,
                select(arena_problems.c.validator_type)
                .where(arena_problems.c.id == problem_id)
                .scalar_subquery()
                .label("validator_type"),
            )
            .select_from(
                results.join(arena_submission_judgments, results.c.judgment_id == arena_submission_judgments.c.id)
                # A deleted case leaves the result with a NULL case id (#14).
                .outerjoin(arena_test_cases, results.c.test_case_id == arena_test_cases.c.id)
            )
            .where(
                results.c.judgment_id == judgment_id,
                or_(results.c.verdict.is_(None), results.c.verdict != Verdict.AC.value),
            )
        )
    ).one_or_none()
    if row is None:
        return None
    output_diff: OutputComparison | None = None
    diff_withheld: DiffWithheld | None = None
    compares_expected_output = ProblemValidatorType(row.validator_type) is not ProblemValidatorType.OUTPUT_CHECKER
    if compares_expected_output and row.verdict in OUTPUT_MISMATCH_VERDICTS:
        outcome = await _expected_output_diff(session, guard or ExpectedOutputGuard(), problem_id=problem_id, row=row)
        if isinstance(outcome, DiffWithheld):
            diff_withheld = outcome
        else:
            output_diff = outcome
    return StoppingCaseResult(
        verdict=row.verdict,
        stdout_excerpt=row.stdout_excerpt,
        output_diff=output_diff,
        is_sample=bool(row.is_sample),
        test_case_ordinal=row.test_case_ordinal,
        stderr_excerpt=row.stderr_excerpt,
        exit_signal_description=describe_signal(row.exit_signal) if row.exit_signal is not None else None,
        internal_failure=bool(row.internal_failure),
        diff_withheld=diff_withheld,
    )
