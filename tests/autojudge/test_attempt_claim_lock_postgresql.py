#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A stale attempt cannot write past a replacement's takeover, on real PostgreSQL (#390).

Each claim-fenced writer locks its run row ``FOR SHARE`` before writing. The
stale attempt therefore waits for a takeover in flight and then loses, and a
takeover that starts while the stale write is uncommitted waits for it, so the
replacement's dispatch clears the row.
"""

from __future__ import annotations

import asyncio

import pytest
from _claim_lock_pg_helpers import (
    CASE,
    JUDGMENT,
    NEW,
    OLD,
    WRITERS,
    Writer,
    backend_pid,
    background,
    case_attempt,
    claim_engine,  # noqa: F401 -- pytest fixture
    dispatch_id,
    dispatch_owner_column,
    owner_of,
    paused,
    row_count,
    wait_until_blocked,
)
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from autojudge.db import DatabaseAccess
from autojudge.types import JudgmentOwnershipLost, QueueEntry
from shared import db_schema
from shared.enumerations import Verdict

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]

_BY_NAME = {writer.name: writer for writer in WRITERS}


async def _old_dispatch(connection: AsyncConnection, writer: Writer) -> str:
    column, owner = dispatch_owner_column(writer)
    if writer.name == "profiling-result":
        return ""
    return await dispatch_id(connection, column, owner, OLD[owner])


@pytest.mark.parametrize("writer", WRITERS, ids=lambda writer: writer.name)
async def test_a_stale_write_waits_for_a_takeover_in_flight_and_then_loses(
    claim_engine: AsyncEngine,  # noqa: F811
    writer: Writer,
) -> None:
    async with (
        claim_engine.connect() as replacement,
        claim_engine.connect() as stale,
        claim_engine.connect() as observer,
        background() as tasks,
    ):
        old_dispatch = await _old_dispatch(observer, writer)
        owner = owner_of(writer, old_dispatch)
        takeover_db, takeover = paused(replacement)
        tasks.release_on_exit(takeover.release)
        dispatching = tasks.start(writer.dispatch(takeover_db))
        await asyncio.wait_for(takeover.reached.wait(), timeout=5)

        pid = await backend_pid(stale)
        await stale.commit()
        writing = tasks.start(writer.write(DatabaseAccess(stale), old_dispatch))
        await wait_until_blocked(observer, pid)

        takeover.release.set()
        await dispatching
        with pytest.raises(JudgmentOwnershipLost):
            await writing

        assert not stale.in_transaction(), "the lost write rolled back and released its locks"
        assert await row_count(observer, writer, owner) == 0, "no row of the stale attempt survives"


@pytest.mark.parametrize("writer", WRITERS, ids=lambda writer: writer.name)
async def test_a_takeover_waits_for_a_stale_write_in_flight_and_then_clears_it(
    claim_engine: AsyncEngine,  # noqa: F811
    writer: Writer,
) -> None:
    async with (
        claim_engine.connect() as replacement,
        claim_engine.connect() as stale,
        claim_engine.connect() as observer,
        background() as tasks,
    ):
        old_dispatch = await _old_dispatch(observer, writer)
        owner = owner_of(writer, old_dispatch)
        stale_db, pause = paused(stale)
        tasks.release_on_exit(pause.release)
        writing = tasks.start(writer.write(stale_db, old_dispatch))
        await asyncio.wait_for(pause.reached.wait(), timeout=5)

        pid = await backend_pid(replacement)
        await replacement.commit()
        dispatching = tasks.start(writer.dispatch(DatabaseAccess(replacement)))
        await wait_until_blocked(observer, pid)

        pause.release.set()
        await writing
        await dispatching

        if writer.dispatch_clears:
            assert await row_count(observer, writer, owner) == 0, "the takeover's delete removed the stale row"
        else:
            # No dispatch deletes case attempts: they are keyed by dispatch. The
            # stale row stays under the old dispatch, and the dispatch the
            # replacement opens next, as the worker does, has none.
            new_dispatch = await DatabaseAccess(replacement).open_judge_dispatch(
                domain="contest", owner_id=JUDGMENT, attempt_token=NEW, queue_entry=QueueEntry()
            )
            assert await row_count(observer, writer, owner) == 1
            assert await row_count(observer, writer, new_dispatch) == 0


@pytest.mark.parametrize("name", ["contest-result", "arena-result"])
async def test_a_replay_of_the_same_outcome_is_accepted_and_a_different_one_raises(
    claim_engine: AsyncEngine,  # noqa: F811
    name: str,
) -> None:
    writer = _BY_NAME[name]
    async with claim_engine.connect() as judge, claim_engine.connect() as observer:
        db = DatabaseAccess(judge)
        await writer.write(db, "")
        await writer.write(db, "")
        owner = owner_of(writer, "")
        assert await row_count(observer, writer, owner) == 1

        table = writer.table
        await judge.execute(table.update().where(table.c[writer.owner_column] == owner).values(verdict=Verdict.TLE))
        await judge.commit()
        with pytest.raises(RuntimeError, match="Conflicting"):
            await writer.write(db, "")
        assert not judge.in_transaction(), "the conflicting replay rolled back"


async def test_a_deleted_contest_case_keeps_its_diagnostics_behind_the_claim(
    claim_engine: AsyncEngine,  # noqa: F811
) -> None:
    async with claim_engine.connect() as judge, claim_engine.connect() as observer:
        dispatch = await dispatch_id(observer, "submission_judgment_id", JUDGMENT, OLD[JUDGMENT])
        await observer.execute(delete(db_schema.test_cases).where(db_schema.test_cases.c.id == CASE[2]))
        await observer.commit()

        db = DatabaseAccess(judge)
        result = {
            "judgment_id": JUDGMENT,
            "test_case_id": CASE[2],
            "test_case_ordinal": 2,
            "wall_time_ms": 1,
            "memory_kb": 1,
            "exit_code": 0,
            "exit_signal": None,
            "stdout_excerpt": b"",
            "stderr_excerpt": b"",
            "attempt_token": OLD[JUDGMENT],
        }
        await db.insert_test_result(verdict=Verdict.AC, case_attempt=case_attempt(dispatch), **result)
        await db.insert_test_result(verdict=Verdict.AC, case_attempt=case_attempt(dispatch), **result)
        with pytest.raises(RuntimeError, match="Conflicting"):
            await db.insert_test_result(verdict=Verdict.WA, **result)

        assert await row_count(observer, _BY_NAME["contest-result"], JUDGMENT) == 1, "the result is retained"
        assert await row_count(observer, _BY_NAME["case-attempt"], dispatch) == 1, "its diagnostics are kept"


async def test_a_deleted_contest_case_writes_nothing_once_the_claim_is_gone(
    claim_engine: AsyncEngine,  # noqa: F811
) -> None:
    async with claim_engine.connect() as judge, claim_engine.connect() as observer:
        dispatch = await dispatch_id(observer, "submission_judgment_id", JUDGMENT, OLD[JUDGMENT])
        await observer.execute(delete(db_schema.test_cases).where(db_schema.test_cases.c.id == CASE[2]))
        await observer.commit()
        await DatabaseAccess(observer).set_judgment_dispatched(JUDGMENT, "worker-b", "worker-b:newer")

        with pytest.raises(JudgmentOwnershipLost):
            await DatabaseAccess(judge).insert_test_result(
                judgment_id=JUDGMENT,
                test_case_id=CASE[2],
                test_case_ordinal=2,
                verdict=Verdict.AC,
                wall_time_ms=1,
                memory_kb=1,
                exit_code=0,
                exit_signal=None,
                stdout_excerpt=b"",
                stderr_excerpt=b"",
                attempt_token=OLD[JUDGMENT],
                case_attempt=case_attempt(dispatch),
            )

        assert not judge.in_transaction()
        assert await row_count(observer, _BY_NAME["case-attempt"], dispatch) == 0
