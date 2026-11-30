#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Disposable PostgreSQL schema and lock probes for the judge snapshot tests.

The schema holds the test-case and result tables with their mutual foreign keys,
so deletes cascade or set null exactly as in production.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path

import pytest
import pytest_asyncio
from _testcase_edit_helpers import CaseSet, domain_case_root, write_case_files
from sqlalchemy import MetaData, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

import autojudge.db._problem as problem_module
from shared import db_schema
from shared.enumerations import JudgmentStatus, ProblemValidatorType
from web.config import settings as web_settings

_TABLES = (
    "problems",
    "test_cases",
    "arena_problems",
    "arena_test_cases",
    "submission_judgments",
    "submission_test_results",
    "arena_submission_judgments",
    "arena_submission_test_results",
    "profiling_runs",
    "profiling_case_results",
    "solution_test_runs",
    "solution_test_case_results",
)
OLD: CaseSet = {1: (b"old 1\n", b"OLD 1\n"), 2: (b"old 2\n", b"OLD 2\n")}
#: Same sizes as OLD, so no size check could tell the two versions apart.
NEW: CaseSet = {1: (b"new 1\n", b"NEW 1\n"), 2: (b"new 2\n", b"NEW 2\n")}
PROBLEM = "problem-a"
OTHER = "problem-b"
ARENA = "arena-a"


@pytest_asyncio.fixture
async def pg_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncEngine]:
    """Create the test-case and result tables in a disposable schema, keeping their mutual foreign keys."""
    monkeypatch.setattr("autojudge.config.settings.PROBLEM_TESTCASE_DIR", str(tmp_path))
    monkeypatch.setattr(problem_module, "SNAPSHOT_FENCE_RETRY_SECONDS", 0.05)
    schema = f"test_snapshot_{uuid.uuid4().hex}"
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
                for name in _TABLES:
                    getattr(db_schema, name).to_metadata(metadata)
                for table in metadata.tables.values():
                    # Trigram search indexes need pg_trgm, which lives outside this schema.
                    for index in tuple(table.indexes):
                        if index.dialect_kwargs.get("postgresql_using") == "gin":
                            table.indexes.discard(index)
                    for constraint in tuple(table.foreign_key_constraints):
                        if constraint.elements[0].target_fullname.split(".")[0] not in _TABLES:
                            table.constraints.remove(constraint)
                # Parents come first in _TABLES, so each table's kept foreign keys resolve.
                for name in _TABLES:
                    await connection.run_sync(partial(metadata.tables[name].create, checkfirst=True))
                await _seed(connection)
        except OSError as exc:
            pytest.skip(f"PostgreSQL is unavailable: {type(exc).__name__}")
        for problem_id in (PROBLEM, OTHER):
            write_case_files(domain_case_root("contest") / problem_id, OLD)
        write_case_files(domain_case_root("arena") / ARENA, OLD)
        yield engine
    finally:
        if created:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def _seed(connection: AsyncConnection) -> None:
    for position, problem_id in enumerate((PROBLEM, OTHER), start=1):
        await connection.execute(
            db_schema.problems.insert().values(
                id=problem_id,
                contest_id="contest",
                ordinal=position,
                title=problem_id,
                color="#000000",
                validator_type=ProblemValidatorType.STANDARD,
            )
        )
        for ordinal in OLD:
            await connection.execute(
                db_schema.test_cases.insert().values(
                    id=f"{problem_id}-tc-{ordinal}", problem_id=problem_id, ordinal=ordinal
                )
            )
    await connection.execute(
        db_schema.arena_problems.insert().values(
            id=ARENA,
            arena_number=1,
            title="arena",
            owner_id="owner",
            problem_statement="x",
            validator_type=ProblemValidatorType.STANDARD,
        )
    )
    for ordinal in OLD:
        await connection.execute(
            db_schema.arena_test_cases.insert().values(id=f"{ARENA}-tc-{ordinal}", problem_id=ARENA, ordinal=ordinal)
        )
    await connection.execute(db_schema.submission_judgments.insert().values(id="judgment", submission_id="submission"))
    await connection.execute(
        db_schema.arena_submission_judgments.insert().values(
            id="arena-judgment", submission_id="arena-submission", status=JudgmentStatus.JUDGING.value
        )
    )
    await connection.execute(
        db_schema.profiling_runs.insert().values(
            id="profiling", problem_id=PROBLEM, language_id="c", source_code="x", source_hash="0" * 64
        )
    )
    await connection.execute(
        db_schema.solution_test_runs.insert().values(
            id="solution",
            problem_id=PROBLEM,
            language_id="c",
            source_code="x",
            source_hash="0" * 64,
            source_size_bytes=1,
            triggered_by_label="judge",
        )
    )


async def backend_pid(connection: AsyncConnection | AsyncSession) -> int:
    pid = await connection.scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


async def wait_until_blocked(observer: AsyncConnection, pid: int) -> None:
    """Confirm the backend waits on a lock, rather than merely being scheduled late."""

    async def blocked() -> None:
        while not await observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(blocked(), timeout=5)
