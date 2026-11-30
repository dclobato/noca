#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena's expected-output diff against an editor Save in flight, on real PostgreSQL (#14).

An editor Save promotes a problem's directory before it commits. The diff reader
takes the same ``FOR KEY SHARE`` lock the judge's snapshot takes, so it waits the
Save out and then sees the generation the Save committed -- never the new bytes
under the old generation. A Save that holds the row past the reader's lock
timeout costs the page its diff, not the page. The tests live beside the judge's
own snapshot-lock tests because they share that disposable schema.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from _snapshot_pg_helpers import ARENA, NEW, backend_pid, wait_until_blocked
from _testcase_edit_helpers import domain_case_root, write_case_files
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import arena.services.arena_stopping_case_result as stopping_module
from arena.config import settings as arena_settings
from arena.services.arena_stopping_case_result import ExpectedOutputGuard, load_stopping_case_result
from autojudge.config import settings as autojudge_settings
from shared import db_schema

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]

_JUDGMENT = "arena-judgment"


@pytest.fixture(autouse=True)
def _arena_root(pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point Arena's reader at the judge's test-case root, where the schema's files live."""
    monkeypatch.setattr(arena_settings, "PROBLEM_TESTCASE_DIR_ROOT", Path(autojudge_settings.PROBLEM_TESTCASE_DIR))
    assert domain_case_root("arena") == arena_settings.PROBLEM_TESTCASE_DIR


async def _seed_wa(engine: AsyncEngine) -> None:
    """A WA on case 2, judged on the generation still published."""
    async with engine.begin() as connection:
        await connection.execute(
            db_schema.arena_submission_test_results.insert().values(
                id="result-1",
                judgment_id=_JUDGMENT,
                test_case_id=f"{ARENA}-tc-2",
                test_case_ordinal=2,
                verdict="WA",
                stdout_excerpt="old 2 wrong\n",
            )
        )
        generation = await connection.scalar(
            select(db_schema.arena_problems.c.artifact_generation).where(db_schema.arena_problems.c.id == ARENA)
        )
        await connection.execute(
            update(db_schema.arena_submission_judgments)
            .where(db_schema.arena_submission_judgments.c.id == _JUDGMENT)
            .values(test_data_generation=generation)
        )


async def test_an_unchanged_problem_shows_its_diff(pg_engine: AsyncEngine) -> None:
    await _seed_wa(pg_engine)
    async with AsyncSession(pg_engine) as session:
        result = await load_stopping_case_result(session, judgment_id=_JUDGMENT, problem_id=ARENA)

    assert result is not None and result.output_diff is not None and not result.test_data_changed


async def test_the_reader_waits_out_a_save_and_then_withholds_the_diff(pg_engine: AsyncEngine) -> None:
    await _seed_wa(pg_engine)
    async with pg_engine.connect() as editor, pg_engine.connect() as observer, AsyncSession(pg_engine) as session:
        # The Save holds the row and has promoted the new files, but has not committed.
        await editor.execute(
            select(db_schema.arena_problems.c.id).where(db_schema.arena_problems.c.id == ARENA).with_for_update()
        )
        write_case_files(domain_case_root("arena") / ARENA, NEW)
        pid = await backend_pid(session)
        reader = asyncio.create_task(load_stopping_case_result(session, judgment_id=_JUDGMENT, problem_id=ARENA))
        await wait_until_blocked(observer, pid)

        await editor.execute(
            update(db_schema.arena_problems)
            .where(db_schema.arena_problems.c.id == ARENA)
            .values(artifact_generation=db_schema.arena_problems.c.artifact_generation + 1)
        )
        await editor.commit()
        result = await reader

    assert result is not None
    assert result.output_diff is None and result.test_data_changed, "never a diff against the new bytes"


async def test_a_lock_held_past_the_timeout_costs_only_the_diff(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_wa(pg_engine)
    monkeypatch.setattr(stopping_module, "PROBLEM_LOCK_TIMEOUT_MS", 200)
    async with pg_engine.connect() as editor, AsyncSession(pg_engine) as session:
        await editor.execute(
            select(db_schema.arena_problems.c.id).where(db_schema.arena_problems.c.id == ARENA).with_for_update()
        )
        result = await asyncio.wait_for(
            load_stopping_case_result(session, judgment_id=_JUDGMENT, problem_id=ARENA), timeout=5
        )
        # The request's own transaction is still usable for the rest of the page.
        assert await session.scalar(text("SELECT 1")) == 1
        await editor.rollback()

    assert result is not None
    assert (result.test_case_ordinal, result.verdict) == (2, "WA")
    assert result.output_diff is None and result.diff_unavailable, "a timeout is not proof of an edit"


async def test_a_shared_guard_waits_for_a_held_row_once(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch feedback renders many results; a held row costs the page one timeout, not one each."""
    await _seed_wa(pg_engine)
    monkeypatch.setattr(stopping_module, "PROBLEM_LOCK_TIMEOUT_MS", 200)
    attempts: list[str] = []
    real = stopping_module._readable_generation

    async def counted(session: AsyncSession, problem_id: str) -> int | None:
        attempts.append(problem_id)
        return await real(session, problem_id)

    monkeypatch.setattr(stopping_module, "_readable_generation", counted)
    guard = ExpectedOutputGuard()
    async with pg_engine.connect() as editor, AsyncSession(pg_engine) as session:
        await editor.execute(
            select(db_schema.arena_problems.c.id).where(db_schema.arena_problems.c.id == ARENA).with_for_update()
        )
        results = [
            await load_stopping_case_result(session, judgment_id=_JUDGMENT, problem_id=ARENA, guard=guard)
            for _student in range(3)
        ]
        await editor.rollback()

    assert attempts == [ARENA]
    assert all(result is not None and result.diff_unavailable for result in results)


@pytest.mark.parametrize("held", [False, True])
async def test_the_requests_own_lock_timeout_survives_the_guard(pg_engine: AsyncEngine, held: bool) -> None:
    await _seed_wa(pg_engine)
    async with pg_engine.connect() as editor, AsyncSession(pg_engine) as session:
        if held:
            await editor.execute(
                select(db_schema.arena_problems.c.id).where(db_schema.arena_problems.c.id == ARENA).with_for_update()
            )
        await session.execute(text("SET LOCAL lock_timeout = '250ms'"))
        result = await load_stopping_case_result(session, judgment_id=_JUDGMENT, problem_id=ARENA)

        assert await session.scalar(text("SELECT current_setting('lock_timeout')")) == "250ms"
        await editor.rollback()

    assert result is not None and (result.output_diff is None) is held
