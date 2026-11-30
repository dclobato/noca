#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
autojudge/db/_problem.py

Mixin for problem resource limits and the job-local test-case snapshot.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from pathlib import Path

from sqlalchemy import Table, and_, case, func, literal, select, text
from sqlalchemy.exc import DBAPIError

from autojudge.db._validator_dispatch import _ValidatorDispatchMixin
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.testcase_snapshot import (
    SnapshotCase,
    SnapshotRow,
    TestCaseDataError,
    TestCaseDomain,
    TestCaseSnapshot,
    read_snapshot_files,
)
from autojudge.types import ProblemLimits
from shared.db_schema import arena_problems as _arena_problem
from shared.db_schema import arena_test_cases as _arena_test_case
from shared.db_schema import problem_language_limits as _problem_language_limit
from shared.db_schema import problems as _problem
from shared.db_schema import test_cases as _test_case
from shared.enumerations import ProblemValidatorType
from shared.services.problem_package.journal import journal_root_for
from shared.services.problem_package.publication_fence import unresolved_publication
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy, output_policy_for

logger = logging.getLogger(__name__)

#: Longest wait for an editor Save that holds the problem row. Far below the
#: reaper's stale threshold, which must already cover compilation.
SNAPSHOT_LOCK_TIMEOUT_MS = 60_000
#: Reads attempted while an unresolved edit journal fences the problem.
SNAPSHOT_FENCE_ATTEMPTS = 5
#: Pause between fenced reads, with the row lock released.
SNAPSHOT_FENCE_RETRY_SECONDS = 0.5

#: PostgreSQL ``lock_not_available``, raised when ``lock_timeout`` expires.
_LOCK_NOT_AVAILABLE = "55P03"


def _domain_storage(domain: TestCaseDomain) -> tuple[Table, Table, Path]:
    """Return the problem table, test-case table, and test-case root of a domain."""
    from autojudge.config import settings

    if domain == "arena":
        return _arena_problem, _arena_test_case, settings.arena_testcase_dir
    return _problem, _test_case, settings.contest_testcase_dir


def _is_lock_timeout(exc: DBAPIError) -> bool:
    """Report whether a driver error is an expired ``lock_timeout``."""
    code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
    return code == _LOCK_NOT_AVAILABLE


async def _finish_despite_cancellation[T](future: asyncio.Future[T]) -> None:
    """Wait for ``future`` to finish, absorbing further cancellation meanwhile.

    A worker thread cannot be interrupted, so a cancelled snapshot must not release
    its row lock while the thread is still reading files.
    """
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            continue
        except BaseException:
            return


def _fenced_read(
    problem_id: str,
    testcase_dir: Path,
    rows: Sequence[SnapshotRow],
    policy: TestCaseOutputPolicy,
) -> tuple[SnapshotCase, ...] | Path:
    """Check the edit-journal fence, then read the files: the blocking half of a snapshot.

    Returns:
        The cases, or the path of the journal that blocks the read.
    """
    blocking = unresolved_publication(journal_root_for(testcase_dir), problem_id)
    if blocking is not None:
        return blocking
    return read_snapshot_files(problem_id, testcase_dir, rows, policy)


class _ProblemMixin(_ValidatorDispatchMixin):
    """Database operations for problem limits and the test-case snapshot."""

    #: The blocking read run under the lock; replaceable so tests can pause it.
    _snapshot_reader: Callable[..., tuple[SnapshotCase, ...] | Path] = staticmethod(_fenced_read)

    async def load_test_case_snapshot(self, domain: TestCaseDomain, problem_id: str) -> TestCaseSnapshot:
        """Read every published test case of a problem as one version.

        Called once per dispatch, right after the attempt's committed claim and
        before compilation, so the job judges this copy whatever is published
        while it runs. Each read is its own short transaction:

        1. ``FOR KEY SHARE`` on the problem row waits for an editor Save holding
           ``FOR UPDATE`` and keeps a new one from locking until the read ends,
           while plain updates of the row's other columns proceed.
        2. With the lock held, the edit-journal fence is checked and every file
           of the committed rows is read in a worker thread.
        3. The commit releases the lock.

        A Save whose commit failed, or whose process died, releases the lock
        before its old directory is back; its journal is still on disk then, so
        the read is retried briefly with the lock released.

        Args:
            domain: ``"contest"`` or ``"arena"``.
            problem_id: The problem to read.

        Returns:
            The job-local copy.

        Raises:
            TestCaseDataError: If the problem is gone, or its rows and files are
                missing or disagree.
            JudgeOperationalError: ``DATABASE`` when an editor Save holds the row
                past the lock timeout; ``ASSET_UNAVAILABLE`` when an unresolved
                edit journal still fences the problem after every retry.
        """
        blocking: Path | None = None
        for attempt in range(SNAPSHOT_FENCE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(SNAPSHOT_FENCE_RETRY_SECONDS)
            result = await self._read_snapshot_once(domain, problem_id)
            if isinstance(result, TestCaseSnapshot):
                return result
            blocking = result
            logger.warning("Test cases of %s problem %s are fenced by edit journal %s", domain, problem_id, blocking)
        raise JudgeOperationalError(
            OperationalFailureReason.ASSET_UNAVAILABLE,
            f"Test-case publication of {domain} problem '{problem_id}' is unresolved (edit journal {blocking}).",
        )

    async def _read_snapshot_once(self, domain: TestCaseDomain, problem_id: str) -> TestCaseSnapshot | Path:
        """Run one locked read; return the snapshot or the blocking journal's path."""
        problem_table, case_table, testcase_dir = _domain_storage(domain)
        try:
            if self._conn.dialect.name == "postgresql":
                await self._conn.execute(text(f"SET LOCAL lock_timeout = '{int(SNAPSHOT_LOCK_TIMEOUT_MS)}ms'"))
            problem = (
                await self._conn.execute(
                    select(problem_table.c.validator_type, problem_table.c.artifact_generation)
                    .where(problem_table.c.id == problem_id)
                    .with_for_update(read=True, key_share=True)
                )
            ).one_or_none()
            if problem is None:
                raise TestCaseDataError(f"Problem '{problem_id}' no longer exists.")
            rows = [
                SnapshotRow(
                    test_case_id=row.id,
                    ordinal=row.ordinal,
                    output_size_bytes=row.output_size_bytes,
                    reference_size_bytes=row.reference_size_bytes,
                )
                for row in await self._conn.execute(
                    select(
                        case_table.c.id,
                        case_table.c.ordinal,
                        case_table.c.output_size_bytes,
                        case_table.c.reference_size_bytes,
                    )
                    .where(case_table.c.problem_id == problem_id)
                    .order_by(case_table.c.ordinal)
                )
            ]
            validator_type = ProblemValidatorType(problem.validator_type)
            validator = (
                await self.get_custom_validator_dispatch_state(domain, problem_id) if domain == "contest" else None
            )
            reader = asyncio.ensure_future(
                asyncio.to_thread(
                    self._snapshot_reader, problem_id, testcase_dir, rows, output_policy_for(validator_type)
                )
            )
            try:
                read = await asyncio.shield(reader)
            except asyncio.CancelledError:
                await _finish_despite_cancellation(reader)
                raise
            await self._conn.commit()
        except DBAPIError as exc:
            await self._rollback_quietly()
            if _is_lock_timeout(exc):
                raise JudgeOperationalError(
                    OperationalFailureReason.DATABASE,
                    f"An editor Save held {domain} problem '{problem_id}' past {SNAPSHOT_LOCK_TIMEOUT_MS} ms.",
                ) from exc
            raise
        except BaseException:
            await self._rollback_quietly()
            raise
        if isinstance(read, Path):
            return read
        return TestCaseSnapshot(
            problem_id=problem_id,
            validator_type=validator_type,
            artifact_generation=int(problem.artifact_generation),
            cases=read,
            validator=validator,
        )

    async def _rollback_quietly(self) -> None:
        """Roll back the snapshot transaction, completing even if cancelled."""
        rollback = asyncio.ensure_future(self._conn.rollback())
        await _finish_despite_cancellation(rollback)
        if not rollback.cancelled() and rollback.exception() is not None:
            logger.warning("Could not roll back a test-case snapshot: %s", rollback.exception())

    async def get_problem_limits(self, problem_id: str, language_id: str) -> ProblemLimits:
        """
        Fetch resource limits for a problem with optional per-language overrides.

        Uses COALESCE so a language-specific entry overrides the base problem
        limits; if no override exists, the base problem values are returned.

        Args:
            problem_id: UUID of the problem.
            language_id: Language identifier used to look up per-language limits.

        Returns:
            ProblemLimits with the effective resource caps.

        Raises:
            LookupError: If problem_id does not exist.
        """
        row = await self._conn.execute(
            select(
                func.coalesce(_problem_language_limit.c.time_limit_ms, _problem.c.time_limit_ms).label("time_limit_ms"),
                func.coalesce(_problem_language_limit.c.memory_limit_kb, _problem.c.memory_limit_kb).label(
                    "memory_limit_kb"
                ),
                func.coalesce(_problem_language_limit.c.pids_limit, _problem.c.pids_limit).label("pids_limit"),
                func.coalesce(_problem_language_limit.c.output_limit_in_bytes, _problem.c.output_limit_in_bytes).label(
                    "output_limit_in_bytes"
                ),
                case(
                    (_problem_language_limit.c.problem_id.isnot(None), _problem_language_limit.c.repetitions),
                    else_=literal(1),
                ).label("repetitions"),
            )
            .select_from(
                _problem.outerjoin(
                    _problem_language_limit,
                    and_(
                        _problem_language_limit.c.problem_id == _problem.c.id,
                        _problem_language_limit.c.language_id == language_id,
                    ),
                )
            )
            .where(_problem.c.id == problem_id)
        )
        result = row.fetchone()
        if result is None:
            raise LookupError(f"Problem '{problem_id}' not found in database")
        return ProblemLimits(
            time_limit_ms=result.time_limit_ms,
            memory_limit_kb=result.memory_limit_kb,
            pids_limit=result.pids_limit,
            output_limit_in_bytes=result.output_limit_in_bytes,
            repetitions=result.repetitions,
        )
