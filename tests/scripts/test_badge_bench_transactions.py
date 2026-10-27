#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The benchmark's owned mode: the cycle's physical transactions, recorded and summed (#323).

On SQLite, with the runner's order of installation (the stage timer, then the
step names) and with both instrumentation levels: each physical transaction is
named by its step, in order; a rolled-back page attempt and a restage are
recorded and counted in ``pass_total``; the committed write counts match the
database even when an attempt wrote and was rolled back, while the writer's
attempted totals do not; the owned phases, the side-file folding and the command
line carry the mode. SQLite has no advisory lock, so its cycle has no ``lock``
or ``release_unlock`` transaction. PostgreSQL is in
``test_badge_bench_transactions_postgresql`` and ``test_badge_bench_owned_postgresql``.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from scripts.badge_bench import steps
from scripts.badge_bench.cli import _parser
from scripts.badge_bench.metrics import SqlStats, StageTimer, install, select_targets, uninstall
from scripts.badge_bench.modes import run_owned
from scripts.badge_bench.report import phases, read_side_file
from scripts.badge_bench.runner import _PREFIXES
from scripts.badge_bench.steps import CYCLE, PAGE_EMPTY, REBOUND
from scripts.badge_bench.transactions import TransactionLog, summarize
from shared.db_schema.arena import arena_notifications, arena_user_badges
from shared.enumerations import Verdict
from shared.services import arena_badge_cycle, arena_badge_reconcile
from shared.services.arena_badge_reconcile import StaleBadgePage
from tests.shared.test_arena_new_badges_service import _new_problem, _new_user, _submit

_JUDGED = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _JUDGED + timedelta(hours=2)
_USERS = 3
_CYCLE_STEPS = ["claim", "staging", *["page"] * _USERS, PAGE_EMPTY, "completion", "release_drop"]


class _Serialization(Exception):
    sqlstate = "40001"


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> None:
    """Commit ``_USERS`` users who each solved a problem, before anything is measured."""
    for index in range(_USERS):
        user = await _new_user(session)
        await _submit(session, user, await _new_problem(session, user), Verdict.AC, _JUDGED + timedelta(minutes=index))
    await session.commit()


@pytest_asyncio.fixture(params=["minimal", "full"])
async def instrumented(
    request: pytest.FixtureRequest, world: None, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[TransactionLog, StageTimer]]:
    """A log and a stage timer installed as the runner installs them, every rebind undone afterwards."""
    for module_name, name in REBOUND:
        module = importlib.import_module(module_name)
        monkeypatch.setattr(module, name, getattr(module, name))
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)
    timer = StageTimer()
    install(timer, select_targets(_PREFIXES, CYCLE, minimal=request.param == "minimal"))
    stats = SqlStats(timer=timer)
    log = TransactionLog(stats)
    steps.install(log)
    stats.attach(engine.sync_engine)
    log.attach(engine.sync_engine)
    try:
        yield log, timer
    finally:
        log.detach()
        stats.detach(engine.sync_engine)
        uninstall()


def _steps(log: TransactionLog) -> list[str]:
    return [record["step"] for record in log.records]


async def _ledger_counts(engine: AsyncEngine) -> tuple[int, int]:
    async with AsyncSession(engine) as session:
        badges = (await session.execute(select(func.count()).select_from(arena_user_badges))).scalar_one()
        notes = (await session.execute(select(func.count()).select_from(arena_notifications))).scalar_one()
    return badges, notes


async def test_every_physical_transaction_is_named_by_its_step_and_summed(
    engine: AsyncEngine, instrumented: tuple[TransactionLog, StageTimer]
) -> None:
    log, _ = instrumented
    measured = await run_owned(engine, log, _NOW)
    assert _steps(log) == _CYCLE_STEPS
    assert all((record["outcome"], record["end"]) == ("commit", "commit") for record in log.records)
    assert [record["index"] for record in log.records] == list(range(len(log.records)))
    pages = [record for record in log.records if record["step"] == "page"]
    assert all(record["statements"] > 0 for record in pages)
    assert all(not any(name.startswith("_") for name in record) for record in log.records), "no private keys"
    seconds = measured["seconds"]
    assert seconds["pass_total"] == pytest.approx(sum(record["seconds"] for record in log.records), abs=1e-3)
    assert seconds["api_elapsed"] >= seconds["pass_total"]
    assert seconds["outside_transactions"] == pytest.approx(seconds["api_elapsed"] - seconds["pass_total"], abs=1e-3)
    assert seconds["longest_transaction"] == pytest.approx(max(r["seconds"] for r in log.records), abs=1e-4)
    assert measured["release"]["result"] == "returned" and seconds["release"] > 0, "the envelope, apart"
    assert measured["cycle"]["pages"] == _USERS
    badges, notes = await _ledger_counts(engine)
    assert measured["write_counts"] == {"inserted": badges, "reanchored": 0, "revoked": 0, "notified": notes}
    assert notes == _USERS and badges >= _USERS
    assert sum(record["counts"]["notified"] for record in pages) == _USERS, "each page carries its own counts"


async def test_committed_counts_ignore_an_attempt_that_wrote_and_was_rolled_back(
    engine: AsyncEngine,
    instrumented: tuple[TransactionLog, StageTimer],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    log, timer = instrumented
    real = arena_badge_cycle.reconcile_page
    calls = 0

    async def wrote_then_failed(page_session: AsyncSession, page: list[str]) -> Any:
        nonlocal calls
        calls += 1
        result = await real(page_session, page)  # the page's awards and notification are written
        if calls == 2:
            raise DBAPIError("COMMIT", {}, _Serialization())
        return result

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", wrote_then_failed)
    measured = await run_owned(engine, log, _NOW)
    failed = [record for record in log.records if record["outcome"] != "commit"]
    assert [(r["step"], r["outcome"], r["end"], r["counts"]) for r in failed] == [
        ("page", "error:40001", "rollback", None)
    ]
    assert measured["cycle"]["retries"] == 1
    badges, notes = await _ledger_counts(engine)
    committed = measured["write_counts"]
    assert (committed["inserted"], committed["notified"]) == (badges, notes)
    assert notes == _USERS, "no notification from the rolled-back attempt survived, none was lost"
    attempted = timer.results.get("apply_badge_awards")
    if request.node.callspec.params["instrumented"] == "minimal":
        assert attempted is None, "minimal instrumentation doesn't time the writer: no attempted totals at all"
    else:
        assert attempted is not None and attempted["inserted"] > badges, "they include the rolled-back attempt"
    totals = measured["transactions"]
    assert totals["rolled_back"] == 1 and totals["seconds"] > totals["committed_seconds"]
    assert measured["seconds"]["pass_total"] == pytest.approx(totals["seconds"], abs=1e-4), "the attempt is counted"


class _CommitLost(sqlite3.OperationalError):
    sqlstate = "40001"


async def test_a_page_whose_commit_fails_after_its_work_counts_nothing(
    engine: AsyncEngine, instrumented: tuple[TransactionLog, StageTimer], monkeypatch: pytest.MonkeyPatch
) -> None:
    log, _ = instrumented
    real_page, real_commit = arena_badge_cycle.reconcile_page, AsyncAdapt_aiosqlite_connection.commit
    calls, armed = 0, False

    async def arms_the_commit(page_session: AsyncSession, page: list[str]) -> Any:
        nonlocal calls, armed
        calls += 1
        result = await real_page(page_session, page)
        armed = calls == 2  # the page's work returns; its commit then fails
        return result

    def commit(connection: AsyncAdapt_aiosqlite_connection) -> None:
        nonlocal armed
        if armed:  # as a server that aborts the transaction at COMMIT: nothing of it survives
            armed = False
            connection.rollback()
            raise _CommitLost("commit lost")
        real_commit(connection)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", arms_the_commit)
    monkeypatch.setattr(AsyncAdapt_aiosqlite_connection, "commit", commit)
    measured = await run_owned(engine, log, _NOW)
    failed = [record for record in log.records if record["outcome"] != "commit"]
    assert [(r["step"], r["outcome"], r["end"], r["counts"]) for r in failed] == [
        ("page", "error:40001", "commit_failed", None)
    ], "the page's counts are dropped with its commit"
    badges, notes = await _ledger_counts(engine)
    assert (measured["write_counts"]["inserted"], measured["write_counts"]["notified"]) == (badges, notes)
    assert notes == _USERS and measured["cycle"]["retries"] == 1


async def test_a_restage_is_a_second_staging_transaction(
    engine: AsyncEngine, instrumented: tuple[TransactionLog, StageTimer], monkeypatch: pytest.MonkeyPatch
) -> None:
    log, _ = instrumented
    real = arena_badge_cycle.reconcile_page
    calls = 0

    async def stale_once(page_session: AsyncSession, page: list[str]) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise StaleBadgePage("an anchor is gone")
        return await real(page_session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", stale_once)
    measured = await run_owned(engine, log, _NOW)
    assert _steps(log)[:4] == ["claim", "staging", "page", "staging"]
    assert (log.records[2]["outcome"], log.records[2]["end"]) == ("error:StaleBadgePage", "rollback")
    assert measured["cycle"]["restages"] == 1
    assert measured["seconds"]["staging"] == pytest.approx(
        sum(record["seconds"] for record in log.records if record["step"] == "staging"), abs=1e-3
    )


def test_a_tree_without_the_owned_cycle_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, CYCLE)
    with pytest.raises(RuntimeError, match="no owned badge cycle"):
        steps.install(TransactionLog(SqlStats()))


def test_the_summary_counts_every_transaction_and_the_longest_committed() -> None:
    records = [
        {"step": "lock", "seconds": 0.1, "outcome": "commit", "statements": 1, "max_params": 1},
        {"step": "page", "seconds": 2.0, "outcome": "error:40P01", "statements": 4, "max_params": 9},
        {"step": "page", "seconds": 1.5, "outcome": "commit", "statements": 5, "max_params": 7},
    ]
    totals = summarize(records)
    assert (totals["count"], totals["rolled_back"], totals["seconds"], totals["committed_seconds"]) == (3, 1, 3.6, 1.6)
    assert (totals["longest_committed"], totals["longest_committed_step"], totals["max_params"]) == (1.5, "page", 9)
    assert totals["by_step"]["page"] == {
        "count": 2,
        "seconds": 3.5,
        "max_seconds": 2.0,
        "statements": 9,
        "max_params": 9,
    }
    assert summarize([])["longest_committed_step"] is None


def test_owned_phases_come_from_the_transactions() -> None:
    stages = {
        "run_badge_cycle > _full_pass > _stage > in_step > build_pass_population > stage_read_ranges": {"seconds": 0.5}
    }
    result = {"mode": "owned", "seconds": {"staging": 2.0, "pages": 7.0, "pass_total": 9.5}, "stages": stages}
    assert phases(result) == {"staging": 2.0, "pages": 7.0, "full_pass": 9.5, "range_staging": 0.5}


def test_the_side_file_folds_transactions(tmp_path: Path) -> None:
    side = tmp_path / "run.side.jsonl"
    lines = [{"type": "transaction", "step": "lock", "index": 0}, {"type": "transaction", "step": "claim", "index": 1}]
    side.write_text("\n".join(json.dumps(line) for line in lines) + '\n{"type": "transac', encoding="utf-8")
    assert [entry["step"] for entry in read_side_file(side)["transactions"]] == ["lock", "claim"]


@pytest.mark.parametrize("command", [["run", "--seed-db", "s", "--label", "l"], ["suite", "--scenario", "coverage"]])
def test_run_and_suite_take_the_mode(command: list[str]) -> None:
    base = ["--admin-dsn", "postgresql://bench@localhost:5432/postgres"]
    assert _parser().parse_args([*base, *command]).mode == "single"
    assert _parser().parse_args([*base, *command, "--mode", "owned"]).mode == "owned"
    with pytest.raises(SystemExit):
        _parser().parse_args([*base, *command, "--mode", "paged"])
