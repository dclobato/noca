#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Publish test-case edits the way an editor Save does, for judge snapshot tests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import Table, delete, event, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from autojudge.config import settings as autojudge_settings
from autojudge.testcase_snapshot import TestCaseDomain
from shared.db_schema import arena_test_cases, test_cases
from shared.services.problem_editor_save import lock_problem_row, open_save_swap
from shared.services.problem_package.edit_swap import commit_with_edit_swap

#: ``ordinal -> (input, reference)``; a ``None`` reference writes no ``.out``.
CaseSet = Mapping[int, tuple[bytes, bytes | None]]


def domain_case_root(domain: TestCaseDomain) -> Path:
    """Return the judge's configured test-case root of a domain."""
    return autojudge_settings.arena_testcase_dir if domain == "arena" else autojudge_settings.contest_testcase_dir


def case_table(domain: TestCaseDomain) -> Table:
    """Return the test-case table of a domain."""
    return arena_test_cases if domain == "arena" else test_cases


def write_case_files(directory: Path, cases: CaseSet, *, checker: bool = False) -> None:
    """Write a complete case set into ``directory``."""
    directory.mkdir(parents=True, exist_ok=True)
    for ordinal, (data, reference) in cases.items():
        (directory / f"{ordinal:03d}.in").write_bytes(data)
        if reference is not None:
            ext = "ref" if checker else "out"
            (directory / f"{ordinal:03d}.{ext}").write_bytes(reference)


async def publish_cases(
    engine: AsyncEngine,
    domain: TestCaseDomain,
    problem_id: str,
    cases: CaseSet,
    *,
    deleted: Sequence[int] = (),
    checker: bool = False,
) -> None:
    """Replace a problem's case set through the editor's real swap.

    The row lock, generation bump, journal, whole-directory promotion, and commit
    are the production ones. Surviving rows keep their ids, as an editor Save keeps
    ``source_id``; the rows of ``deleted`` ordinals are removed.

    Args:
        engine: The database the judge reads.
        domain: ``"contest"`` or ``"arena"``.
        problem_id: The problem to edit.
        cases: The complete published set after the edit.
        deleted: Ordinals whose rows the edit deletes.
    """
    table = case_table(domain)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        assert await lock_problem_row(session, domain, problem_id)
        swap = await open_save_swap(
            session, domain=domain, problem_id=problem_id, testcase_dir=domain_case_root(domain)
        )
        write_case_files(swap.stage_test_cases(seed=False), cases, checker=checker)
        for ordinal, (data, reference) in cases.items():
            await session.execute(
                update(table)
                .where(table.c.problem_id == problem_id, table.c.ordinal == ordinal)
                .values(
                    input_size_bytes=len(data),
                    output_size_bytes=None if checker or reference is None else len(reference),
                    reference_size_bytes=len(reference) if checker and reference is not None else None,
                )
            )
        if deleted:
            await session.execute(delete(table).where(table.c.problem_id == problem_id, table.c.ordinal.in_(deleted)))
        await commit_with_edit_swap(session, swap)


async def enforce_sqlite_foreign_keys(engine: AsyncEngine) -> None:
    """Make every new SQLite connection enforce foreign keys, as PostgreSQL does."""

    def _enable(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    event.listen(engine.sync_engine, "connect", _enable)
    await engine.dispose()
