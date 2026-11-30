#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Opening a whole test-case file for download under the problem lock.

An editor action promotes its staged directory **before** it commits. A
download that resolved its case from rows it read earlier could therefore open
a file a concurrent reorder has just moved under that ordinal -- another case's
file -- and stream it. This helper decides and opens together:

1. inside a savepoint, take ``FOR KEY SHARE`` on the problem row, with a bounded
   ``lock_timeout`` that is restored afterwards. An editor action holds
   ``FOR UPDATE`` from before it promotes until it commits, so this waits it out
   and keeps the next one from promoting;
2. run the caller's ``recheck``: access decided before that wait may be stale --
   the problem's ownership transferred, or the caller's access revoked, while the
   request queued behind an editor action -- so the caller re-decides it from
   fresh rows;
3. re-select the case with a fresh Core query (never the ORM identity map);
4. refuse while an edit journal says the directory may not match the rows;
5. **open** the file;
6. end the request's transaction, releasing the lock.

Promotion replaces the directory by rename, so the handle opened in step 5 keeps
the inode that was authorized in step 3 however long the download takes.

The owner's reference and sample-output downloads use :func:`open_case_reference_file`.
Public sample pages, print views, booklets, Arena PDFs, public archive snapshots,
and owner edit forms use :func:`locked_problem_connection`, which runs inside a
Core savepoint on the caller's own connection and rolls back only that savepoint
on exit, releasing the row lock immediately without rolling back the caller's
transaction or expiring its ORM objects.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
from fastapi import HTTPException
from sqlalchemy import Select, Table, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from shared.db_schema import arena_problems, arena_test_cases, problems, test_cases
from shared.enumerations import ProblemValidatorType
from shared.services.pinned_file import PinnedFile, open_pinned_file
from shared.services.problem_package.journal import journal_root_for
from shared.services.problem_package.promotion import ImportDomain
from shared.services.problem_package.publication_fence import unresolved_publication
from shared.services.testcase_files import get_testcase_path

logger = logging.getLogger(__name__)

#: How long a download waits for an editor action holding the problem row.
DOWNLOAD_LOCK_TIMEOUT_MS = 3000

#: Seconds a refused download suggests waiting before retrying.
RETRY_AFTER_SECONDS = 5

#: PostgreSQL ``lock_not_available``, raised when ``lock_timeout`` expires.
_LOCK_NOT_AVAILABLE = "55P03"

#: Re-decides access from fresh rows once the lock is held; refuses by raising.
type Recheck = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class LockedProblemRow:
    """Problem columns read fresh while holding the row lock.

    Attributes:
        validator_type: The problem's current validation strategy.
        public_export_generation: The problem's current public-export generation.
    """

    validator_type: ProblemValidatorType
    public_export_generation: int


class TestCaseReadUnavailable(Exception):
    """The file cannot be read consistently right now; answer ``503``.

    Raised when the problem row stayed locked past the timeout, or when an edit
    journal fences the problem's directory.
    """


class TestCaseNotPublic(Exception):
    """There is nothing to serve; answer ``404``.

    The route raises the same error for a missing case and an absent file.
    """


def read_unavailable_error() -> HTTPException:
    """Return the ``503`` a refused download answers with.

    Returns:
        HTTPException: ``503 Service Unavailable`` with ``Retry-After``.
    """
    return HTTPException(
        status_code=503,
        detail="The test data is being changed; try again in a few seconds.",
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


def _tables(domain: ImportDomain) -> tuple[Table, Table]:
    """Return the problem and test-case tables of ``domain``."""
    if domain == "arena":
        return arena_problems, arena_test_cases
    return problems, test_cases


def tables_for_domain(domain: ImportDomain) -> tuple[Table, Table]:
    """Return the Core ``(problem_table, test_case_table)`` pair for ``domain``.

    Args:
        domain: ``"contest"`` or ``"arena"``.

    Returns:
        tuple[Table, Table]: The domain's problem and test-case Core tables.
    """
    return _tables(domain)


@asynccontextmanager
async def locked_problem_connection(
    session: AsyncSession,
    *,
    domain: ImportDomain,
    problem_id: str,
    testcase_dir: Path,
    timeout_ms: int = DOWNLOAD_LOCK_TIMEOUT_MS,
    recheck: Recheck | None = None,
    block_metadata_updates: bool = False,
) -> AsyncIterator[tuple[AsyncConnection, LockedProblemRow]]:
    """Hold a problem-row lock behind the edit-journal fence on a single connection.

    Uses a Core savepoint on ``session``'s own connection (no second pool checkout)
    and unconditionally rolls back only that savepoint in ``finally``. On
    PostgreSQL, ``ROLLBACK TO SAVEPOINT`` immediately releases the row lock and
    reverts ``SET LOCAL lock_timeout`` without ending the caller's outer
    transaction or expiring its loaded ORM objects.

    Args:
        session: Caller's active async database session.
        domain: ``"contest"`` or ``"arena"``.
        problem_id: Problem primary key to lock.
        testcase_dir: Domain-specific test-case root (for the edit-journal fence).
        timeout_ms: Bounded ``lock_timeout`` in milliseconds on PostgreSQL.
        recheck: Optional under-lock access check; refuses by raising.
        block_metadata_updates: When ``True``, take ``FOR SHARE`` instead of
            ``FOR KEY SHARE`` so non-key problem-row ``UPDATE``s (such as
            ``bump_public_export_generation``) cannot commit while reading
            generation-covered metadata alongside the generation.

    Yields:
        tuple[AsyncConnection, LockedProblemRow]: The locked Core connection and
        the freshly read problem row metadata.

    Raises:
        TestCaseNotPublic: If the problem row does not exist.
        TestCaseReadUnavailable: If the lock timed out or an edit journal fences
            the problem's directory.
    """
    problem_table, _ = _tables(domain)
    conn = await session.connection()
    is_postgresql = conn.dialect.name == "postgresql"
    nested = await conn.begin_nested()
    try:
        try:
            if is_postgresql:
                await conn.execute(
                    text("SELECT set_config('lock_timeout', :value, true)"),
                    {"value": f"{timeout_ms}ms"},
                )
            query = (
                select(problem_table.c.validator_type, problem_table.c.public_export_generation)
                .where(problem_table.c.id == problem_id)
                .with_for_update(read=True, key_share=not block_metadata_updates)
            )
            row = (await conn.execute(query)).one_or_none()
        except DBAPIError as exc:
            if not _is_lock_timeout(exc):
                raise
            logger.info("Locked read of problem %s refused: its row stayed locked", problem_id)
            raise TestCaseReadUnavailable(problem_id) from exc
        if row is None:
            raise TestCaseNotPublic(problem_id)
        if recheck is not None:
            await recheck()
        journal_root = journal_root_for(testcase_dir)
        if await anyio.to_thread.run_sync(unresolved_publication, journal_root, problem_id) is not None:
            logger.info("Locked read of problem %s refused: a publication is unresolved", problem_id)
            raise TestCaseReadUnavailable(problem_id)
        locked_row = LockedProblemRow(
            validator_type=ProblemValidatorType(row.validator_type),
            public_export_generation=int(row.public_export_generation),
        )
        yield conn, locked_row
    finally:
        with anyio.CancelScope(shield=True):
            if nested.is_active:
                await nested.rollback()


def _is_lock_timeout(exc: DBAPIError) -> bool:
    """Report whether a driver error is an expired ``lock_timeout``."""
    code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
    return code == _LOCK_NOT_AVAILABLE


async def _set_lock_timeout(session: AsyncSession, value: str) -> None:
    """Set ``lock_timeout`` for the rest of the current transaction."""
    await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": value})


async def _lock_problem(session: AsyncSession, problem_table: Table, problem_id: str) -> ProblemValidatorType:
    """Take ``FOR KEY SHARE`` on the problem row.

    Raises:
        TestCaseNotPublic: If the problem is gone or is not an output checker.
        TestCaseReadUnavailable: If the row stayed locked past the timeout.
    """
    is_postgresql = session.get_bind().dialect.name == "postgresql"
    try:
        async with session.begin_nested():
            previous = None
            if is_postgresql:
                previous = await session.scalar(text("SELECT current_setting('lock_timeout')"))
                await _set_lock_timeout(session, f"{DOWNLOAD_LOCK_TIMEOUT_MS}ms")
            strategy = await session.scalar(
                select(problem_table.c.validator_type)
                .where(problem_table.c.id == problem_id)
                .with_for_update(read=True, key_share=True)
            )
            if previous is not None:
                await _set_lock_timeout(session, previous)
    except DBAPIError as exc:
        if not _is_lock_timeout(exc):
            raise
        logger.info("Test-case download of problem %s refused: its row stayed locked", problem_id)
        raise TestCaseReadUnavailable(problem_id) from exc
    if strategy is None:
        raise TestCaseNotPublic(problem_id)
    return ProblemValidatorType(strategy)


async def _lock_checker_problem(session: AsyncSession, problem_table: Table, problem_id: str) -> None:
    """Require the checker strategy after taking the publication lock."""
    if await _lock_problem(session, problem_table, problem_id) is not ProblemValidatorType.OUTPUT_CHECKER:
        raise TestCaseNotPublic(problem_id)


async def lock_testcase_publication(
    session: AsyncSession,
    domain: ImportDomain,
    problem_id: str,
    testcase_dir: Path,
) -> None:
    """Lock and fence a problem's published test data until the caller finishes its read."""
    problem_table, _ = _tables(domain)
    await _lock_problem(session, problem_table, problem_id)
    if await anyio.to_thread.run_sync(unresolved_publication, journal_root_for(testcase_dir), problem_id) is not None:
        raise TestCaseReadUnavailable(problem_id)


async def _open_locked(
    session: AsyncSession,
    *,
    domain: ImportDomain,
    problem_id: str,
    testcase_dir: Path,
    case_query: Select[tuple[int]],
    ext: str,
    filename_for: Callable[[int], str],
    recheck: Recheck | None,
) -> PinnedFile:
    """Run the locked decide-and-open sequence and end the transaction.

    Raises:
        TestCaseNotPublic: If the problem, case or file is not there.
        TestCaseReadUnavailable: If the lock timed out or a journal fences it.
        Exception: Whatever ``recheck`` raised, after the rollback.
    """
    problem_table, _ = _tables(domain)
    try:
        await _lock_checker_problem(session, problem_table, problem_id)
        if recheck is not None:
            await recheck()
        ordinal = await session.scalar(case_query)
        if ordinal is None:
            raise TestCaseNotPublic(problem_id)
        journal_root = journal_root_for(testcase_dir)
        if await anyio.to_thread.run_sync(unresolved_publication, journal_root, problem_id) is not None:
            logger.info("Test-case download of problem %s refused: a publication is unresolved", problem_id)
            raise TestCaseReadUnavailable(problem_id)
        path = get_testcase_path(problem_id, int(ordinal), ext, testcase_dir)
        try:
            pinned = await open_pinned_file(path, filename_for(int(ordinal)))
        except FileNotFoundError as exc:
            raise TestCaseNotPublic(problem_id) from exc
    except BaseException:
        with anyio.CancelScope(shield=True):
            await session.rollback()
        raise
    try:
        # The routes write nothing; ending the transaction releases the row lock
        # now instead of holding it for the whole download.
        with anyio.CancelScope(shield=True):
            await session.rollback()
    except BaseException:
        pinned.close()
        raise
    return pinned


async def open_case_reference_file(
    session: AsyncSession,
    *,
    domain: ImportDomain,
    problem_id: str,
    test_case_id: str,
    testcase_dir: Path,
    recheck: Recheck | None = None,
    sample_output: bool = False,
) -> PinnedFile:
    """Open a checker case's reference or sample output by its stable id.

    Resolving the case by id under the lock means a reorder that committed
    while the owner clicked still serves *that* case's reference. The request's
    transaction is rolled back before this returns.

    Args:
        session: The request's session.
        domain: ``"contest"`` or ``"arena"``.
        problem_id: The problem.
        test_case_id: The case's primary key.
        testcase_dir: The domain's test-case root.
        recheck: Re-decides the caller's right to the problem from fresh rows
            under the lock, raising to refuse.

    Returns:
        PinnedFile: The open reference output.

    Raises:
        TestCaseNotPublic: For a non-checker problem, a case of another problem,
            or an absent reference.
        TestCaseReadUnavailable: If the lock timed out or a journal fences it.
    """
    _, case_table = _tables(domain)
    query = select(case_table.c.ordinal).where(
        case_table.c.problem_id == problem_id,
        case_table.c.id == test_case_id,
    )
    if sample_output:
        query = query.where(case_table.c.is_sample.is_(True))
    return await _open_locked(
        session,
        domain=domain,
        problem_id=problem_id,
        testcase_dir=testcase_dir,
        case_query=query,
        ext="out" if sample_output else "ref",
        filename_for=lambda found: f"{found:03d}.out" if sample_output else f"{found:03d}.ref",
        recheck=recheck,
    )
