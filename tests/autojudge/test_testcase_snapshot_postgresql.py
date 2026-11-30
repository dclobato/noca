#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real PostgreSQL locking between the judge's snapshot and the editor's Save.

The editor side is the production code: ``lock_problem_row``, ``open_save_swap``,
``EditArtifactSwap``, and ``commit_with_edit_swap``, over a disposable schema that
keeps the test-case foreign keys.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from _snapshot_pg_helpers import (
    NEW,
    OTHER,
    PROBLEM,
    backend_pid,
    wait_until_blocked,
)
from _testcase_edit_helpers import CaseSet, domain_case_root, write_case_files
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

import autojudge.db._problem as problem_module
from autojudge.db import DatabaseAccess
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.testcase_snapshot import TestCaseSnapshot
from shared import db_schema
from shared.services.problem_editor_save import lock_problem_row, open_save_swap
from shared.services.problem_package.edit_swap import EditArtifactSwap, commit_with_edit_swap
from shared.services.problem_package.journal import JOURNAL_VERSION, PromotionState, journal_root_for

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]


async def _open_save(session: AsyncSession, cases: CaseSet, problem_id: str = PROBLEM) -> EditArtifactSwap:
    """Lock the problem, open its swap, and stage ``cases``, as an editor Save does."""
    assert await lock_problem_row(session, "contest", problem_id)
    swap = await open_save_swap(
        session, domain="contest", problem_id=problem_id, testcase_dir=domain_case_root("contest")
    )
    write_case_files(swap.stage_test_cases(seed=False), cases)
    return swap


def _inputs(snapshot: TestCaseSnapshot) -> list[bytes]:
    return [case.input_data for case in snapshot.cases]


async def _snapshot(connection: AsyncConnection, problem_id: str = PROBLEM) -> TestCaseSnapshot:
    return await DatabaseAccess(connection).load_test_case_snapshot("contest", problem_id)


# ---------------------------------------------------------------------------
# (a) A successful Save
# ---------------------------------------------------------------------------


async def test_a_snapshot_waits_for_a_save_and_then_reads_only_its_version(pg_engine: AsyncEngine) -> None:
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge, pg_engine.connect() as observer:
        swap = await _open_save(session, NEW)
        pid = await backend_pid(judge)
        await judge.commit()
        reader = asyncio.create_task(_snapshot(judge))
        await wait_until_blocked(observer, pid)

        await commit_with_edit_swap(session, swap)

        assert _inputs(await reader) == [b"new 1\n", b"new 2\n"]


# ---------------------------------------------------------------------------
# (b) A failed Save, in the production undo order
# ---------------------------------------------------------------------------


@pytest.fixture
def paused_restore(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    """Pause ``EditArtifactSwap.rollback`` after the DB rollback released the lock, before the restore."""
    entered, release = threading.Event(), threading.Event()
    original = EditArtifactSwap.rollback

    def paused(self: EditArtifactSwap) -> None:
        entered.set()
        assert release.wait(10)
        original(self)

    monkeypatch.setattr(EditArtifactSwap, "rollback", paused)
    return entered, release


async def _failing_save(session: AsyncSession) -> asyncio.Task[None]:
    swap = await _open_save(session, NEW)

    async def commit_fails() -> None:
        raise RuntimeError("commit failed")

    session.commit = commit_fails  # type: ignore[method-assign]
    return asyncio.create_task(commit_with_edit_swap(session, swap))


async def test_a_failed_save_is_not_read_while_its_old_files_are_restored(
    pg_engine: AsyncEngine, paused_restore: tuple[threading.Event, threading.Event]
) -> None:
    entered, release = paused_restore
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge:
        writer = await _failing_save(session)
        assert await asyncio.to_thread(entered.wait, 5)
        assert (domain_case_root("contest") / PROBLEM / "001.in").read_bytes() == b"new 1\n"

        reader = asyncio.create_task(_snapshot(judge))
        await asyncio.sleep(0.15)
        assert not reader.done(), "the unresolved journal must fence the promoted, uncommitted files"
        release.set()

        with pytest.raises(RuntimeError, match="commit failed"):
            await writer
        assert _inputs(await reader) == [b"old 1\n", b"old 2\n"]


async def test_a_restore_that_never_ends_is_reported_as_unavailable(
    pg_engine: AsyncEngine, paused_restore: tuple[threading.Event, threading.Event], monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = paused_restore
    monkeypatch.setattr(problem_module, "SNAPSHOT_FENCE_ATTEMPTS", 3)
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge:
        writer = await _failing_save(session)
        assert await asyncio.to_thread(entered.wait, 5)
        try:
            with pytest.raises(JudgeOperationalError) as raised:
                await _snapshot(judge)
        finally:
            release.set()
            with pytest.raises(RuntimeError):
                await writer

    assert raised.value.reason is OperationalFailureReason.ASSET_UNAVAILABLE


# ---------------------------------------------------------------------------
# (c) A crashed Save, and journals that cannot be read
# ---------------------------------------------------------------------------


async def _crash_after_promotion(session: AsyncSession, problem_id: str = PROBLEM) -> EditArtifactSwap:
    """Promote NEW over the old rows, then lose the transaction as a dead process would."""
    swap = await _open_save(session, NEW, problem_id)
    await session.flush()
    await asyncio.to_thread(swap.write_journal)
    await asyncio.to_thread(swap.promote)
    await session.rollback()
    return swap


async def _fenced(judge: AsyncConnection, problem_id: str = PROBLEM) -> bool:
    try:
        await _snapshot(judge, problem_id)
    except JudgeOperationalError as exc:
        assert exc.reason is OperationalFailureReason.ASSET_UNAVAILABLE
        return True
    return False


async def test_a_crashed_save_is_fenced_until_its_journal_is_resolved(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(problem_module, "SNAPSHOT_FENCE_ATTEMPTS", 2)
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge:
        swap = await _crash_after_promotion(session)
        assert await _fenced(judge)
        assert not await _fenced(judge, OTHER), "the fence is per problem"

        await asyncio.to_thread(swap.rollback)

        assert _inputs(await _snapshot(judge)) == [b"old 1\n", b"old 2\n"]


async def test_a_committed_journal_does_not_fence(pg_engine: AsyncEngine) -> None:
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge:
        swap = await _open_save(session, NEW)
        await session.flush()
        await asyncio.to_thread(swap.write_journal)
        await asyncio.to_thread(swap.promote)
        await session.commit()
        await asyncio.to_thread(swap._advance, PromotionState.COMMITTED)

        assert _inputs(await _snapshot(judge)) == [b"new 1\n", b"new 2\n"]
        await asyncio.to_thread(swap.finish)


def _replace_journal(content: str) -> Path:
    [journal] = journal_root_for(domain_case_root("contest")).glob("*.journal.json")
    journal.write_text(content, encoding="utf-8")
    return journal


async def test_a_corrupt_journal_fences_every_problem_of_the_domain(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(problem_module, "SNAPSHOT_FENCE_ATTEMPTS", 2)
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge:
        await _crash_after_promotion(session)
        _replace_journal("{truncated")

        assert await _fenced(judge)
        assert await _fenced(judge, OTHER)


async def test_an_unsupported_journal_fences_only_the_problem_it_names(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(problem_module, "SNAPSHOT_FENCE_ATTEMPTS", 2)
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge:
        await _crash_after_promotion(session)
        _replace_journal(json.dumps({"version": JOURNAL_VERSION + 100, "problem_id": PROBLEM}))

        assert await _fenced(judge)
        assert _inputs(await _snapshot(judge, OTHER)) == [b"old 1\n", b"old 2\n"]


async def test_a_journal_cleared_after_the_listing_is_ignored(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge:
        swap = await _crash_after_promotion(session)
        await asyncio.to_thread(swap.rollback)
        journal = journal_root_for(domain_case_root("contest")) / "late.journal.json"
        journal.write_text("{}", encoding="utf-8")

        def cleared(path: Path) -> None:
            path.unlink()
            return None

        monkeypatch.setattr("shared.services.problem_package.publication_fence.read_journal", cleared)

        assert _inputs(await _snapshot(judge)) == [b"old 1\n", b"old 2\n"]


# ---------------------------------------------------------------------------
# (d) The reader blocks writers; cancellation waits for the reader thread
# ---------------------------------------------------------------------------


def _paused_reader(entered: threading.Event, release: threading.Event) -> Callable[..., Any]:
    def reader(*args: Any) -> Any:
        entered.set()
        assert release.wait(10)
        return problem_module._fenced_read(*args)

    return reader


async def _start_paused_snapshot(
    judge: AsyncConnection, entered: threading.Event, release: threading.Event
) -> asyncio.Task[TestCaseSnapshot]:
    db = DatabaseAccess(judge)
    db._snapshot_reader = _paused_reader(entered, release)  # type: ignore[method-assign]
    task = asyncio.create_task(db.load_test_case_snapshot("contest", PROBLEM))
    assert await asyncio.to_thread(entered.wait, 5)
    return task


async def _lock_as_editor(session: AsyncSession) -> bool:
    return await lock_problem_row(session, "contest", PROBLEM)


async def test_a_reading_snapshot_blocks_a_save_until_its_files_are_read(pg_engine: AsyncEngine) -> None:
    entered, release = threading.Event(), threading.Event()
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge, pg_engine.connect() as observer:
        reader = await _start_paused_snapshot(judge, entered, release)
        pid = await backend_pid(session)
        writer = asyncio.create_task(_lock_as_editor(session))
        await wait_until_blocked(observer, pid)
        assert not writer.done()

        release.set()

        assert _inputs(await reader) == [b"old 1\n", b"old 2\n"]
        assert await writer


async def test_a_cancelled_snapshot_keeps_its_lock_until_the_reader_thread_returns(pg_engine: AsyncEngine) -> None:
    entered, release = threading.Event(), threading.Event()
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge, pg_engine.connect() as observer:
        reader = await _start_paused_snapshot(judge, entered, release)
        pid = await backend_pid(session)
        writer = asyncio.create_task(_lock_as_editor(session))
        await wait_until_blocked(observer, pid)

        reader.cancel()
        await asyncio.sleep(0.15)
        assert not writer.done(), "the lock must outlive a reader thread that is still reading"

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await reader
        assert await asyncio.wait_for(writer, timeout=5)


# ---------------------------------------------------------------------------
# (e) Lock timeout
# ---------------------------------------------------------------------------


async def test_a_save_holding_the_row_past_the_timeout_is_a_database_failure(
    pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(problem_module, "SNAPSHOT_LOCK_TIMEOUT_MS", 100)
    async with AsyncSession(pg_engine) as session, pg_engine.connect() as judge:
        assert await _lock_as_editor(session)

        with pytest.raises(JudgeOperationalError) as raised:
            await _snapshot(judge)

        assert raised.value.reason is OperationalFailureReason.DATABASE
        await session.rollback()
        assert _inputs(await _snapshot(judge)) == [b"old 1\n", b"old 2\n"], "the connection stays usable"


async def test_snapshot_updates_of_other_columns_do_not_wait(pg_engine: AsyncEngine) -> None:
    """``FOR KEY SHARE`` leaves plain updates of the problem row free to proceed."""
    entered, release = threading.Event(), threading.Event()
    async with pg_engine.connect() as judge, pg_engine.connect() as other:
        reader = await _start_paused_snapshot(judge, entered, release)
        try:
            await asyncio.wait_for(
                other.execute(
                    update(db_schema.problems).where(db_schema.problems.c.id == PROBLEM).values(title="renamed")
                ),
                timeout=5,
            )
            await other.commit()
        finally:
            release.set()
        await reader
