#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Result rows of a test case deleted while a job runs, on real PostgreSQL.

Each writer locks the case row with ``FOR KEY SHARE`` before inserting, so its row
follows the foreign key's ``ON DELETE`` rule whichever way a concurrent delete
interleaves. Web and Arena keep the snapshot ordinal when the reference becomes null.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from _snapshot_pg_helpers import (
    ARENA,
    PROBLEM,
    backend_pid,
    wait_until_blocked,
)
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from autojudge.db import DatabaseAccess
from shared import db_schema
from shared.enumerations import Verdict

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]


_CASE = f"{PROBLEM}-tc-2"
_ARENA_CASE = f"{ARENA}-tc-2"


def _writers(db: DatabaseAccess) -> dict[str, Callable[[], Awaitable[None]]]:
    excerpts = {"stdout_excerpt": b"", "stderr_excerpt": b""}
    timing = {"wall_time_ms": 1, "memory_kb": 1, "exit_code": 0, "exit_signal": None}
    return {
        "contest": partial(
            db.insert_test_result,
            judgment_id="judgment",
            test_case_id=_CASE,
            test_case_ordinal=2,
            verdict=Verdict.AC,
            **timing,
            **excerpts,
        ),
        "arena": partial(
            db.insert_arena_test_result,
            judgment_id="arena-judgment",
            test_case_id=_ARENA_CASE,
            test_case_ordinal=2,
            verdict=Verdict.WA,
            **timing,
            **excerpts,
        ),
        "profiling": partial(
            db.insert_profiling_case_result,
            profiling_run_id="profiling",
            test_case_id=_CASE,
            ordinal=2,
            verdict=Verdict.AC,
            total_wall_time_ms=1,
            peak_memory_kb=1,
            peak_output_bytes=1,
            peak_pids=1,
            exit_code=0,
        ),
        "solution": partial(
            db.insert_solution_test_case_result,
            solution_test_run_id="solution",
            test_case_id=_CASE,
            ordinal=2,
            verdict=Verdict.AC,
        ),
    }


async def _result_references(connection: AsyncConnection) -> dict[str, list[str | None]]:
    tables = {
        "contest": db_schema.submission_test_results,
        "arena": db_schema.arena_submission_test_results,
        "profiling": db_schema.profiling_case_results,
        "solution": db_schema.solution_test_case_results,
    }
    found = {
        name: list((await connection.execute(select(table.c.test_case_id))).scalars()) for name, table in tables.items()
    }
    await connection.commit()
    return found


async def _delete_case(connection: AsyncConnection) -> None:
    await connection.execute(delete(db_schema.test_cases).where(db_schema.test_cases.c.id == _CASE))
    await connection.execute(delete(db_schema.arena_test_cases).where(db_schema.arena_test_cases.c.id == _ARENA_CASE))


async def test_results_of_a_committed_delete_follow_their_foreign_keys(pg_engine: AsyncEngine) -> None:
    async with pg_engine.connect() as deleter, pg_engine.connect() as judge:
        await _delete_case(deleter)
        await deleter.commit()

        for write in _writers(DatabaseAccess(judge)).values():
            await write()

        assert await _result_references(judge) == {
            "contest": [None],
            "arena": [None],
            "profiling": [],
            "solution": [None],
        }


async def test_the_contest_writer_waits_for_an_in_flight_delete_and_keeps_its_result(pg_engine: AsyncEngine) -> None:
    async with pg_engine.connect() as deleter, pg_engine.connect() as judge, pg_engine.connect() as observer:
        await _delete_case(deleter)
        pid = await backend_pid(judge)
        await judge.commit()
        writers = _writers(DatabaseAccess(judge))
        writer = asyncio.create_task(writers["contest"]())
        await wait_until_blocked(observer, pid)

        await deleter.commit()
        await writer
        for name in ("arena", "profiling", "solution"):
            await writers[name]()

        assert await _result_references(judge) == {
            "contest": [None],
            "arena": [None],
            "profiling": [],
            "solution": [None],
        }


async def test_a_delete_waits_for_the_writer_and_then_applies_its_rule(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with pg_engine.connect() as deleter, pg_engine.connect() as judge, pg_engine.connect() as observer:
        db = DatabaseAccess(judge)
        written, release = asyncio.Event(), asyncio.Event()
        original = db._insert_result_row_once

        async def paused(*args: Any, **kwargs: Any) -> None:
            await original(*args, **kwargs)
            written.set()
            await release.wait()

        monkeypatch.setattr(db, "_insert_result_row_once", paused)
        writer = asyncio.create_task(_writers(db)["contest"]())
        await asyncio.wait_for(written.wait(), timeout=5)
        pid = await backend_pid(deleter)
        removal = asyncio.create_task(_delete_case(deleter))
        await wait_until_blocked(observer, pid)

        release.set()
        await writer
        await removal
        await deleter.commit()

        assert (await _result_references(judge))["contest"] == [None], "the delete nulled the case reference"


async def _arena_rows(connection: AsyncConnection) -> list[tuple[str | None, int, str | None]]:
    results = db_schema.arena_submission_test_results
    rows = await connection.execute(select(results.c.test_case_id, results.c.test_case_ordinal, results.c.verdict))
    found = [(row.test_case_id, row.test_case_ordinal, row.verdict) for row in rows]
    await connection.commit()
    return found


async def test_the_arena_writer_waits_for_an_in_flight_delete_and_keeps_its_row(pg_engine: AsyncEngine) -> None:
    """Arena's history survives the delete: the row keeps its snapshot ordinal and verdict (#14)."""
    async with pg_engine.connect() as deleter, pg_engine.connect() as judge, pg_engine.connect() as observer:
        await _delete_case(deleter)
        pid = await backend_pid(judge)
        await judge.commit()
        writer = asyncio.create_task(_writers(DatabaseAccess(judge))["arena"]())
        await wait_until_blocked(observer, pid)

        await deleter.commit()
        await writer

        assert await _arena_rows(judge) == [(None, 2, Verdict.WA.value)]


async def test_a_delete_waits_for_the_arena_writer_and_then_sets_null(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with pg_engine.connect() as deleter, pg_engine.connect() as judge, pg_engine.connect() as observer:
        db = DatabaseAccess(judge)
        written, release = asyncio.Event(), asyncio.Event()
        original = db._insert_result_row_once

        async def paused(*args: Any, **kwargs: Any) -> None:
            await original(*args, **kwargs)
            written.set()
            await release.wait()

        monkeypatch.setattr(db, "_insert_result_row_once", paused)
        writer = asyncio.create_task(_writers(db)["arena"]())
        await asyncio.wait_for(written.wait(), timeout=5)
        pid = await backend_pid(deleter)
        removal = asyncio.create_task(_delete_case(deleter))
        await wait_until_blocked(observer, pid)

        release.set()
        await writer
        await removal
        await deleter.commit()

        assert await _arena_rows(judge) == [(None, 2, Verdict.WA.value)], "the delete nulled the committed row"


def _interactive_result() -> SimpleNamespace:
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


def _interactive_attempt(db: DatabaseAccess) -> Awaitable[None]:
    return db.insert_interactive_attempt(
        domain="contest",
        owner_id="solution",
        attempt_number=1,
        result=_interactive_result(),
        test_case_ordinal=2,
        attempt_target="solution_test",
    )


async def test_the_interactive_solution_test_writer_waits_for_an_in_flight_delete(pg_engine: AsyncEngine) -> None:
    async with pg_engine.connect() as deleter, pg_engine.connect() as judge, pg_engine.connect() as observer:
        await _delete_case(deleter)
        pid = await backend_pid(judge)
        await judge.commit()
        writer = asyncio.create_task(_interactive_attempt(DatabaseAccess(judge)))
        await wait_until_blocked(observer, pid)

        await deleter.commit()
        await writer

        assert (await _result_references(judge))["solution"] == [None]


async def test_a_delete_waits_for_the_interactive_attempt_and_then_sets_null(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with pg_engine.connect() as deleter, pg_engine.connect() as judge, pg_engine.connect() as observer:
        db = DatabaseAccess(judge)
        written, release = asyncio.Event(), asyncio.Event()

        async def paused(**kwargs: Any) -> None:
            written.set()
            await release.wait()

        monkeypatch.setattr(db, "_insert_case_attempt", paused)
        writer = asyncio.create_task(_interactive_attempt(db))
        await asyncio.wait_for(written.wait(), timeout=5)
        pid = await backend_pid(deleter)
        removal = asyncio.create_task(_delete_case(deleter))
        await wait_until_blocked(observer, pid)

        release.set()
        await writer
        await removal
        await deleter.commit()

        assert (await _result_references(judge))["solution"] == [None]
