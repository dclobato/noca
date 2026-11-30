#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The claim lock order cannot close a cycle with the paths that race a writer (#390).

Writers lock the run row, then the test case, then result rows. Each test sets
up the interleaving that would deadlock under a different order and asserts
that every transaction finishes. A deadlock would surface as PostgreSQL aborting
one of them, so any exception other than the expected ownership loss fails.

The Contest rejudge and the Arena bulk rejudge are not exercised: they never
update a judgment a live attempt owns (they skip or refuse an in-flight one, and
a held Contest judgment lost its token when it was held), so they can only
queue behind a writer, never wait on it while holding something it needs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from _claim_lock_pg_helpers import (
    ARENA_CASE,
    ARENA_JUDGMENT,
    CASE,
    JUDGMENT,
    NEW,
    OLD,
    PROBLEM,
    PROFILING,
    SOLUTION,
    backend_pid,
    background,
    claim_engine,  # noqa: F401 -- pytest fixture
    interactive_result,
    wait_until_blocked,
)
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from autojudge.db import DatabaseAccess
from autojudge.types import JudgmentOwnershipLost
from shared import db_schema
from shared.enumerations import ProfilingStatus, Verdict

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]

_TIMING = {"wall_time_ms": 1, "memory_kb": 1, "exit_code": 0, "exit_signal": None}
_EXCERPTS = {"stdout_excerpt": b"", "stderr_excerpt": b""}


async def _finishes[T](awaitable: Awaitable[T]) -> T:
    """Await within a bound: a deadlock is aborted by PostgreSQL in about a second."""
    return await asyncio.wait_for(awaitable, timeout=15)


async def test_the_arena_save_shape_does_not_deadlock_a_stale_writer(claim_engine: AsyncEngine) -> None:  # noqa: F811
    """Save set-nulls a result row, then renumbers the writer's case; the replacement waits on that row."""
    async with (
        claim_engine.connect() as editor,
        claim_engine.connect() as replacement,
        claim_engine.connect() as stale,
        claim_engine.connect() as observer,
        background() as tasks,
    ):
        await DatabaseAccess(observer).insert_arena_test_result(
            judgment_id=ARENA_JUDGMENT,
            test_case_id=ARENA_CASE[1],
            test_case_ordinal=1,
            verdict=Verdict.AC,
            attempt_token=OLD[ARENA_JUDGMENT],
            **_TIMING,
            **_EXCERPTS,
        )
        # The Arena Save deletes a dropped case first (its result row is set to NULL) ...
        await editor.execute(delete(db_schema.arena_test_cases).where(db_schema.arena_test_cases.c.id == ARENA_CASE[1]))

        replacement_pid = await backend_pid(replacement)
        await replacement.commit()
        dispatching = tasks.start(
            DatabaseAccess(replacement).set_arena_judgment_dispatched(ARENA_JUDGMENT, "worker-b", NEW)
        )
        await wait_until_blocked(observer, replacement_pid)  # its result delete waits on the nulled row

        stale_pid = await backend_pid(stale)
        await stale.commit()
        writing = tasks.start(
            DatabaseAccess(stale).insert_arena_test_result(
                judgment_id=ARENA_JUDGMENT,
                test_case_id=ARENA_CASE[2],
                test_case_ordinal=2,
                verdict=Verdict.WA,
                attempt_token=OLD[ARENA_JUDGMENT],
                **_TIMING,
                **_EXCERPTS,
            )
        )
        await wait_until_blocked(observer, stale_pid)  # on the judgment, holding no case

        # ... then renumbers the survivors, a key update on the writer's case.
        await _finishes(
            editor.execute(
                update(db_schema.arena_test_cases)
                .where(db_schema.arena_test_cases.c.id == ARENA_CASE[2])
                .values(ordinal=db_schema.arena_test_cases.c.ordinal + 10)
            )
        )
        await editor.commit()

        await _finishes(dispatching)
        with pytest.raises(JudgmentOwnershipLost):
            await _finishes(writing)


async def _renumber_contest_cases(editor: Any) -> None:
    """The Contest Save's first step: every case moves to a disjoint range (``FOR UPDATE`` on each)."""
    await editor.execute(
        update(db_schema.test_cases)
        .where(db_schema.test_cases.c.problem_id == PROBLEM)
        .values(ordinal=db_schema.test_cases.c.ordinal + 10)
    )


async def test_the_contest_save_shape_does_not_deadlock_the_interactive_solution_writer(
    claim_engine: AsyncEngine,  # noqa: F811
) -> None:
    """F1: the writer used to delete its old row before locking the case, so Save's set-null waited on it."""
    async with (
        claim_engine.connect() as editor,
        claim_engine.connect() as stale,
        claim_engine.connect() as observer,
        background() as tasks,
    ):
        # A committed row of case 1, which the next attempt-1 write deletes.
        await DatabaseAccess(observer).insert_interactive_attempt(
            domain="contest",
            owner_id=SOLUTION,
            attempt_number=1,
            result=interactive_result(),
            test_case_ordinal=1,
            attempt_target="solution_test",
            attempt_token=OLD[SOLUTION],
        )
        await _renumber_contest_cases(editor)

        stale_pid = await backend_pid(stale)
        await stale.commit()
        writing = tasks.start(
            DatabaseAccess(stale).insert_interactive_attempt(
                domain="contest",
                owner_id=SOLUTION,
                attempt_number=1,
                result=interactive_result(),
                test_case_ordinal=2,
                attempt_target="solution_test",
                attempt_token=OLD[SOLUTION],
            )
        )
        await wait_until_blocked(observer, stale_pid)  # on case 2, holding no result row

        # The Save then deletes case 1, whose ON DELETE SET NULL reaches the committed row.
        await _finishes(editor.execute(delete(db_schema.test_cases).where(db_schema.test_cases.c.id == CASE[1])))
        await editor.commit()
        await _finishes(writing)

        rows = (
            await observer.execute(
                select(db_schema.solution_test_case_results.c.ordinal).where(
                    db_schema.solution_test_case_results.c.solution_test_run_id == SOLUTION
                )
            )
        ).all()
        assert [row.ordinal for row in rows] == [2], "the attempt-1 write replaced the earlier row"


async def test_the_contest_save_shape_does_not_deadlock_a_standard_writer(
    claim_engine: AsyncEngine,  # noqa: F811
) -> None:
    async with (
        claim_engine.connect() as editor,
        claim_engine.connect() as stale,
        claim_engine.connect() as observer,
        background() as tasks,
    ):
        await _renumber_contest_cases(editor)
        stale_pid = await backend_pid(stale)
        await stale.commit()
        writing = tasks.start(
            DatabaseAccess(stale).insert_test_result(
                judgment_id=JUDGMENT,
                test_case_id=CASE[2],
                verdict=Verdict.AC,
                attempt_token=OLD[JUDGMENT],
                **_TIMING,
                **_EXCERPTS,
            )
        )
        await wait_until_blocked(observer, stale_pid)
        await _finishes(editor.execute(delete(db_schema.test_cases).where(db_schema.test_cases.c.id == CASE[1])))
        await editor.commit()
        await _finishes(writing)


@pytest.mark.parametrize("writer_name", ["profiling", "solution"])
async def test_removing_a_problem_does_not_deadlock_a_writer_on_its_runs(
    claim_engine: AsyncEngine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    writer_name: str,
) -> None:
    """The removal cascades to cases and runs; it locks the runs first, as the writers do."""
    from web.models.problem import Problem
    from web.services.problem_service.ordering import remove_problem_and_resequence

    # The session is entered before the tracker, so on a failure the tracker
    # cancels the removal that uses it before the session closes.
    async with (
        claim_engine.connect() as stale,
        claim_engine.connect() as observer,
        AsyncSession(claim_engine, expire_on_commit=False) as session,
        background() as tasks,
    ):
        # Submissions RESTRICT a problem's removal, as in production: removal
        # is for a problem nobody has submitted to yet.
        await observer.execute(delete(db_schema.submissions).where(db_schema.submissions.c.problem_id == PROBLEM))
        await observer.commit()
        db = DatabaseAccess(stale)
        holding_run, release = asyncio.Event(), tasks.release_on_exit(asyncio.Event())
        original = db._lock_live_test_case

        async def after_the_claim(table: Any, test_case_id: str | None) -> str | None:
            holding_run.set()  # the run row is locked FOR SHARE; the case is not yet
            await release.wait()
            return await original(table, test_case_id)

        monkeypatch.setattr(db, "_lock_live_test_case", after_the_claim)
        if writer_name == "profiling":
            write = db.insert_profiling_case_result(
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
            )
        else:
            write = db.insert_solution_test_case_result(
                solution_test_run_id=SOLUTION,
                test_case_id=CASE[2],
                ordinal=2,
                verdict=Verdict.AC,
                attempt_token=OLD[SOLUTION],
            )
        writing = tasks.start(write)
        await _finishes(holding_run.wait())

        problem = await session.get(Problem, PROBLEM)
        assert problem is not None
        removal_pid = await backend_pid(session)
        removing = tasks.start(
            remove_problem_and_resequence(session, SimpleNamespace(id="contest"), problem)  # type: ignore[arg-type]
        )
        await wait_until_blocked(observer, removal_pid)  # on the run, before touching any case

        release.set()
        await _finishes(writing)
        await _finishes(removing)
        await session.commit()

        remaining = await observer.scalar(select(db_schema.problems.c.id).where(db_schema.problems.c.id == PROBLEM))
        assert remaining is None


async def test_a_force_rejudge_of_a_held_judgment_revokes_a_stale_writer(
    claim_engine: AsyncEngine,  # noqa: F811
) -> None:
    from arena.services.admin_submission_service import force_rejudge_arena_submission

    async with claim_engine.connect() as stale, claim_engine.connect() as observer, background() as tasks:
        await observer.execute(
            update(db_schema.arena_submission_judgments)
            .where(db_schema.arena_submission_judgments.c.id == ARENA_JUDGMENT)
            .values(held_at=datetime.now(UTC))
        )
        await observer.commit()

        async with AsyncSession(claim_engine, expire_on_commit=False) as session:
            job = await force_rejudge_arena_submission(session, submission_id="arena-submission")
            assert job is not None

            stale_pid = await backend_pid(stale)
            await stale.commit()
            writing = tasks.start(
                DatabaseAccess(stale).insert_arena_test_result(
                    judgment_id=ARENA_JUDGMENT,
                    test_case_id=ARENA_CASE[2],
                    test_case_ordinal=2,
                    verdict=Verdict.WA,
                    attempt_token=OLD[ARENA_JUDGMENT],
                    **_TIMING,
                    **_EXCERPTS,
                )
            )
            await wait_until_blocked(observer, stale_pid)
            await session.commit()

        with pytest.raises(JudgmentOwnershipLost):
            await _finishes(writing)


async def test_a_profiling_failure_after_an_aborted_transaction_still_fails_the_run(
    claim_engine: AsyncEngine,  # noqa: F811
) -> None:
    """A deadlock aborts the worker's transaction; marking the run failed must not trip over it."""
    async with claim_engine.connect() as judge, claim_engine.connect() as observer:
        with pytest.raises(DBAPIError):
            await judge.execute(text("SELECT 1 / 0"))

        await DatabaseAccess(judge).set_profiling_failed(PROFILING, "boom", attempt_token=OLD[PROFILING])

        status = await observer.scalar(
            select(db_schema.profiling_runs.c.status).where(db_schema.profiling_runs.c.id == PROFILING)
        )
        assert status == ProfilingStatus.FAILED
