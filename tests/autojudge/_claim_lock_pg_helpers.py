#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Disposable PostgreSQL schema, seeds and pause seams for the attempt-claim lock tests (#390).

Every table of the shared schema is created in a throwaway schema. Foreign keys
among the judging tables (owners, test cases, results, attempts, dispatches,
submissions) are kept, so cascades and key locks behave as in production; those
pointing at accounts, languages and contests are dropped, so the seeds stay small.

Each owner starts in flight, claimed by its ``OLD`` token. A test plays the stale attempt
with that token and the replacement with the real dispatch accessor and ``NEW``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from _snapshot_pg_helpers import backend_pid, wait_until_blocked
from sqlalchemy import MetaData, Table, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from autojudge.db import DatabaseAccess
from autojudge.standard_case_attempts import StandardCaseAttempt
from autojudge.types import QueueEntry
from shared import db_schema
from shared.db_schema import metadata as shared_metadata
from shared.enumerations import JudgmentStatus, ProblemValidatorType, ProfilingStatus, Verdict
from web.config import settings as web_settings

__all__ = ["backend_pid", "wait_until_blocked"]

PROBLEM = "problem-a"
ARENA = "arena-a"
ARENA_USER = "arena-user"
JUDGMENT = "judgment"
ARENA_JUDGMENT = "arena-judgment"
PROFILING = "profiling"
SOLUTION = "solution"
CASE = {1: f"{PROBLEM}-tc-1", 2: f"{PROBLEM}-tc-2"}
ARENA_CASE = {1: f"{ARENA}-tc-1", 2: f"{ARENA}-tc-2"}
#: The stale attempt's token per owner; tokens are unique across dispatches.
OLD = {owner: f"worker-a:old-{owner}" for owner in (JUDGMENT, ARENA_JUDGMENT, PROFILING, SOLUTION)}
NEW = "worker-b:new-attempt"

#: Tables whose mutual foreign keys stay; a foreign key to any other table is dropped.
_KEPT = frozenset(
    {
        "problems",
        "test_cases",
        "arena_users",
        "arena_problems",
        "arena_test_cases",
        "submissions",
        "submission_judgments",
        "submission_test_results",
        "submission_interactive_attempts",
        "submission_judgment_audit",
        "arena_submissions",
        "arena_submission_judgments",
        "arena_submission_test_results",
        "arena_submission_interactive_attempts",
        "profiling_runs",
        "profiling_case_results",
        "solution_test_runs",
        "solution_test_case_results",
        "judge_dispatches",
        "judge_case_attempts",
    }
)


@pytest_asyncio.fixture
async def claim_engine() -> AsyncIterator[AsyncEngine]:
    """Create the shared schema in a disposable PostgreSQL schema and seed in-flight owners."""
    schema = f"test_claim_{uuid.uuid4().hex}"
    engine = create_async_engine(
        web_settings.db_url, poolclass=NullPool, connect_args={"server_settings": {"search_path": schema}}
    )
    created = False
    try:
        try:
            async with engine.begin() as connection:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                created = True
                metadata = MetaData()
                for table in shared_metadata.sorted_tables:
                    table.to_metadata(metadata)
                for table in metadata.tables.values():
                    # Trigram search indexes need pg_trgm, which lives outside this schema.
                    for index in tuple(table.indexes):
                        if index.dialect_kwargs.get("postgresql_using") == "gin":
                            table.indexes.discard(index)
                    for constraint in tuple(table.foreign_key_constraints):
                        if constraint.elements[0].target_fullname.split(".")[0] not in _KEPT:
                            table.constraints.remove(constraint)
                await connection.run_sync(metadata.create_all)
                await _seed(connection)
        except OSError as exc:
            pytest.skip(f"PostgreSQL is unavailable: {type(exc).__name__}")
        async with engine.connect() as connection:
            db = DatabaseAccess(connection)
            for domain, owner, target in (
                ("contest", JUDGMENT, "submission"),
                ("arena", ARENA_JUDGMENT, "submission"),
                ("contest", SOLUTION, "solution_test"),
            ):
                await db.open_judge_dispatch(
                    domain=domain,
                    owner_id=owner,
                    attempt_token=OLD[owner],
                    queue_entry=QueueEntry(),
                    attempt_target=target,
                )
        yield engine
    finally:
        if created:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def _seed(connection: AsyncConnection) -> None:
    started = datetime.now(UTC)
    source = {"language_id": "c", "source_code": "x", "source_hash": "0" * 64, "source_size_bytes": 1}
    await connection.execute(
        db_schema.problems.insert().values(
            id=PROBLEM,
            contest_id="contest",
            ordinal=1,
            title=PROBLEM,
            color="#000000",
            validator_type=ProblemValidatorType.STANDARD,
        )
    )
    for ordinal, case_id in CASE.items():
        await connection.execute(db_schema.test_cases.insert().values(id=case_id, problem_id=PROBLEM, ordinal=ordinal))
    await connection.execute(
        db_schema.arena_users.insert().values(
            id=ARENA_USER, nome="Arena user", email_normalizado="arena@example.com", password_hash="x"
        )
    )
    await connection.execute(
        db_schema.arena_problems.insert().values(
            id=ARENA,
            arena_number=1,
            title="arena",
            owner_id=ARENA_USER,
            problem_statement="x",
            validator_type=ProblemValidatorType.STANDARD,
        )
    )
    for ordinal, case_id in ARENA_CASE.items():
        await connection.execute(
            db_schema.arena_test_cases.insert().values(id=case_id, problem_id=ARENA, ordinal=ordinal)
        )
    await connection.execute(
        db_schema.submissions.insert().values(id="submission", problem_id=PROBLEM, team_id="team", **source)
    )
    await connection.execute(
        db_schema.submission_judgments.insert().values(
            id=JUDGMENT,
            submission_id="submission",
            status=JudgmentStatus.JUDGING,
            attempt_token=OLD[JUDGMENT],
            started_at=started,
        )
    )
    await connection.execute(
        db_schema.arena_submissions.insert().values(
            id="arena-submission", problem_id=ARENA, user_id=ARENA_USER, **source
        )
    )
    await connection.execute(
        db_schema.arena_submission_judgments.insert().values(
            id=ARENA_JUDGMENT,
            submission_id="arena-submission",
            status=JudgmentStatus.JUDGING.value,
            attempt_token=OLD[ARENA_JUDGMENT],
            started_at=started,
        )
    )
    await connection.execute(
        db_schema.profiling_runs.insert().values(
            id=PROFILING,
            problem_id=PROBLEM,
            language_id="c",
            source_code="x",
            source_hash="0" * 64,
            status=ProfilingStatus.RUNNING,
            attempt_token=OLD[PROFILING],
        )
    )
    await connection.execute(
        db_schema.solution_test_runs.insert().values(
            id=SOLUTION,
            triggered_by_label="judge",
            status=JudgmentStatus.JUDGING.value,
            attempt_token=OLD[SOLUTION],
            started_at=started,
            problem_id=PROBLEM,
            **source,
        )
    )


class PausedCommit:
    """A connection proxy whose next ``commit()`` waits for ``release``.

    Every accessor commits internally, so pausing at the commit is the one seam
    that stops any writer, or the real dispatch accessors, with its locks held.
    """

    def __init__(self, connection: AsyncConnection) -> None:
        self._connection = connection
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self._armed = True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    async def commit(self) -> None:
        if self._armed:
            self._armed = False
            self.reached.set()
            await self.release.wait()
        await self._connection.commit()


class Background:
    """Tasks and pauses of one test, all released and finished on exit.

    A regression makes a writer stop waiting where a test expects it to, and
    the test then fails while another task is still paused with locks held.
    Releasing every pause and cancelling every task before the connections
    close lets the test fail instead of hanging on those locks.
    """

    def __init__(self) -> None:
        self._tasks: list[asyncio.Task[Any]] = []
        self._releases: list[asyncio.Event] = []

    def start(self, awaitable: Awaitable[Any]) -> asyncio.Task[Any]:
        """Run ``awaitable`` as a tracked task."""
        task = asyncio.ensure_future(awaitable)
        self._tasks.append(task)
        return task

    def release_on_exit(self, event: asyncio.Event) -> asyncio.Event:
        """Set ``event`` on exit, so a paused task can finish."""
        self._releases.append(event)
        return event

    async def aclose(self) -> None:
        for event in self._releases:
            event.set()
        for task in self._tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


@asynccontextmanager
async def background() -> AsyncIterator[Background]:
    """Yield a ``Background`` that releases and finishes everything it tracks on exit."""
    tracked = Background()
    try:
        yield tracked
    finally:
        await tracked.aclose()


def paused(connection: AsyncConnection) -> tuple[DatabaseAccess, PausedCommit]:
    """Return a ``DatabaseAccess`` whose first commit pauses, and the pause handle."""
    proxy = PausedCommit(connection)
    db = DatabaseAccess(connection)
    db._conn = proxy  # type: ignore[assignment]
    return db, proxy


def interactive_result() -> SimpleNamespace:
    """Return the minimal interactive attempt result the writers persist."""
    return SimpleNamespace(
        classification=SimpleNamespace(verdict=Verdict.AC),
        crash_reason=None,
        validator_exit_code=0,
        validator_signal=None,
        watchdog_stalled_side=None,
        wall_time_ms=1,
        memory_kb=1,
        contestant_output_bytes=1,
        contestant_exit_code=0,
        contestant_signal=None,
        contestant_stderr_excerpt=b"",
        validator_stderr_excerpt=b"",
        transcript=None,
    )


async def dispatch_id(connection: AsyncConnection, owner_column: str, owner_id: str, token: str) -> str:
    """Return the ``judge_dispatches`` row a token opened for an owner."""
    found = await connection.scalar(
        select(db_schema.judge_dispatches.c.id).where(
            db_schema.judge_dispatches.c[owner_column] == owner_id,
            db_schema.judge_dispatches.c.attempt_token == token,
        )
    )
    await connection.commit()
    assert isinstance(found, str)
    return found


def case_attempt(dispatch: str, ordinal: int = 2) -> StandardCaseAttempt:
    """Return a standard case attempt of ``dispatch`` that raised before measuring."""
    now = datetime.now(UTC)
    return StandardCaseAttempt(dispatch, ordinal, 1, now, now, 5, None, None)


@dataclass(frozen=True)
class Writer:
    """One claim-fenced writer: how the stale attempt writes and how the replacement takes over.

    Attributes:
        name: Test id.
        write: Starts the stale attempt's write on a ``DatabaseAccess``.
        dispatch: Runs the replacement's real dispatch accessor with ``NEW``.
        table: Table the write lands in.
        owner_column: Column of ``table`` naming the owner (``judge_case_attempts``: its dispatch).
        dispatch_clears: Whether the replacement's dispatch deletes the owner's rows of ``table``.
    """

    name: str
    write: Callable[[DatabaseAccess, str], Awaitable[None]]
    dispatch: Callable[[DatabaseAccess], Awaitable[None]]
    table: Table
    owner_column: str
    dispatch_clears: bool = True


_TIMING = {"wall_time_ms": 1, "memory_kb": 1, "exit_code": 0, "exit_signal": None}
_EXCERPTS = {"stdout_excerpt": b"", "stderr_excerpt": b""}


def _contest_dispatch(db: DatabaseAccess) -> Awaitable[None]:
    return db.set_judgment_dispatched(JUDGMENT, "worker-b", NEW)


def _arena_dispatch(db: DatabaseAccess) -> Awaitable[None]:
    return db.set_arena_judgment_dispatched(ARENA_JUDGMENT, "worker-b", NEW)


def _solution_dispatch(db: DatabaseAccess) -> Awaitable[None]:
    return db.set_solution_test_dispatched(SOLUTION, "worker-b", NEW)


WRITERS: tuple[Writer, ...] = (
    Writer(
        "contest-result",
        lambda db, _d: db.insert_test_result(
            judgment_id=JUDGMENT,
            test_case_id=CASE[2],
            verdict=Verdict.AC,
            attempt_token=OLD[JUDGMENT],
            **_TIMING,
            **_EXCERPTS,
        ),
        _contest_dispatch,
        db_schema.submission_test_results,
        "judgment_id",
    ),
    Writer(
        "arena-result",
        lambda db, _d: db.insert_arena_test_result(
            judgment_id=ARENA_JUDGMENT,
            test_case_id=ARENA_CASE[2],
            test_case_ordinal=2,
            verdict=Verdict.WA,
            attempt_token=OLD[ARENA_JUDGMENT],
            **_TIMING,
            **_EXCERPTS,
        ),
        _arena_dispatch,
        db_schema.arena_submission_test_results,
        "judgment_id",
    ),
    Writer(
        "profiling-result",
        lambda db, _d: db.insert_profiling_case_result(
            profiling_run_id=PROFILING,
            test_case_id=CASE[2],
            ordinal=2,
            verdict=Verdict.AC,
            total_wall_time_ms=1,
            peak_memory_kb=1,
            peak_output_bytes=1,
            peak_pids=1,
            exit_code=0,
            attempt_token=OLD[PROFILING],
        ),
        lambda db: db.set_profiling_dispatched(PROFILING, "worker-b", NEW),
        db_schema.profiling_case_results,
        "profiling_run_id",
    ),
    Writer(
        "solution-result",
        lambda db, _d: db.insert_solution_test_case_result(
            solution_test_run_id=SOLUTION,
            test_case_id=CASE[2],
            ordinal=2,
            verdict=Verdict.AC,
            attempt_token=OLD[SOLUTION],
        ),
        _solution_dispatch,
        db_schema.solution_test_case_results,
        "solution_test_run_id",
    ),
    Writer(
        "case-attempt",
        lambda db, dispatch: db.record_standard_case_attempt(
            case_attempt(dispatch), domain="contest", owner_id=JUDGMENT, attempt_token=OLD[JUDGMENT]
        ),
        _contest_dispatch,
        db_schema.judge_case_attempts,
        "dispatch_id",
        dispatch_clears=False,
    ),
    Writer(
        "contest-interactive",
        lambda db, _d: db.insert_interactive_attempt(
            domain="contest",
            owner_id=JUDGMENT,
            attempt_number=1,
            result=interactive_result(),
            test_case_ordinal=2,
            attempt_token=OLD[JUDGMENT],
        ),
        _contest_dispatch,
        db_schema.submission_interactive_attempts,
        "judgment_id",
    ),
    Writer(
        "arena-interactive",
        lambda db, _d: db.insert_interactive_attempt(
            domain="arena",
            owner_id=ARENA_JUDGMENT,
            attempt_number=1,
            result=interactive_result(),
            test_case_ordinal=2,
            attempt_token=OLD[ARENA_JUDGMENT],
        ),
        _arena_dispatch,
        db_schema.arena_submission_interactive_attempts,
        "judgment_id",
    ),
    Writer(
        "solution-interactive",
        lambda db, _d: db.insert_interactive_attempt(
            domain="contest",
            owner_id=SOLUTION,
            attempt_number=1,
            result=interactive_result(),
            test_case_ordinal=2,
            attempt_target="solution_test",
            attempt_token=OLD[SOLUTION],
        ),
        _solution_dispatch,
        db_schema.solution_test_case_results,
        "solution_test_run_id",
    ),
)


def owner_of(writer: Writer, dispatch: str) -> str:
    """Return the value of ``writer.owner_column`` its rows carry."""
    if writer.owner_column == "dispatch_id":
        return dispatch
    return {
        "submission_test_results": JUDGMENT,
        "submission_interactive_attempts": JUDGMENT,
        "arena_submission_test_results": ARENA_JUDGMENT,
        "arena_submission_interactive_attempts": ARENA_JUDGMENT,
        "profiling_case_results": PROFILING,
        "solution_test_case_results": SOLUTION,
    }[writer.table.name]


async def row_count(connection: AsyncConnection, writer: Writer, owner: str) -> int:
    """Count committed rows of ``writer.table`` for ``owner``, ending the read transaction."""
    count = await connection.scalar(
        select(func.count()).select_from(writer.table).where(writer.table.c[writer.owner_column] == owner)
    )
    await connection.commit()
    return int(count or 0)


def dispatch_owner_column(writer: Writer) -> tuple[str, str]:
    """Return the ``judge_dispatches`` owner column and owner id the writer's dispatch row uses."""
    if writer.name.startswith("arena"):
        return "arena_judgment_id", ARENA_JUDGMENT
    if writer.name.startswith("solution"):
        return "solution_test_run_id", SOLUTION
    return "submission_judgment_id", JUDGMENT
