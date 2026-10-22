#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Measurement plumbing: SQL accounting, stage attribution, RSS and outcome classification."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.badge_bench.metrics import (
    SqlStats,
    StageTimer,
    fingerprint,
    install,
    read_rss_kb,
    select_targets,
    uninstall,
)
from scripts.badge_bench.procs import cgroup_oom_kills, classify, supervise
from scripts.badge_bench.report import read_side_file
from shared.enumerations import ArenaBadge, Verdict
from shared.services import arena_badges  # noqa: F401 -- loads every badge module
from shared.services.arena_badge_writer import apply_badge_awards
from tests.shared.test_arena_new_badges_service import _new_problem, _new_user, _submit

_WHEN = datetime(2026, 6, 22, 12, tzinfo=UTC)


@pytest.fixture
def stats(session: AsyncSession) -> Iterator[SqlStats]:
    """SQL accounting attached to the test engine, detached afterwards."""
    timer = StageTimer()
    recorder = SqlStats(timer=timer, capture=True)
    engine = session.bind.sync_engine  # type: ignore[union-attr]
    recorder.attach(engine)
    yield recorder
    recorder.detach(engine)


def test_fingerprint_collapses_in_lists_and_rows() -> None:
    """IN lists and VALUES rows of any length share one fingerprint."""
    two = "SELECT a FROM t WHERE id IN ($1::VARCHAR, $2::VARCHAR) AND x = $3"
    many = "SELECT a FROM t WHERE id IN ($1::VARCHAR, $2::VARCHAR, $3::VARCHAR, $4::VARCHAR) AND x = $5"
    assert fingerprint(two) == fingerprint(many)
    rows = "INSERT INTO t (a, b) VALUES ($1, $2), ($3, $4), ($5, $6)"
    assert fingerprint(rows) == fingerprint("INSERT INTO t (a, b) VALUES ($1, $2)")
    assert fingerprint(two) != fingerprint(rows)


async def test_sql_stats_count_params_rows_and_failures(session: AsyncSession, stats: SqlStats) -> None:
    """Statements, bind parameters, executemany rows, max params and failures are recorded."""
    await session.execute(text("CREATE TEMP TABLE bench_t (a INTEGER)"))
    await session.execute(text("INSERT INTO bench_t (a) VALUES (:a)"), [{"a": 1}, {"a": 2}, {"a": 3}])
    ids = list(range(40))
    await session.execute(
        text("SELECT a FROM bench_t WHERE a IN :ids").bindparams(bindparam("ids", expanding=True)), {"ids": ids}
    )
    with pytest.raises(Exception, match="no such table"):
        await session.execute(text("SELECT * FROM bench_missing WHERE a = :a"), {"a": 1})
    assert stats.statements == 4
    assert stats.executemany_rows == 3
    assert stats.max_params == 40
    assert stats.bind_params == 3 + 40 + 1
    assert [failure["params"] for failure in stats.failures] == [1]
    assert stats.first_statement_at is not None
    summary = stats.summary()
    assert summary["max_params_one_statement"] == 40
    assert all(entry["seconds"] >= 0 for entry in summary["top"])
    assert stats.captures()  # the slowest execution of each top fingerprint is kept


async def test_stage_timer_nests_and_records_errors() -> None:
    """Inclusive and exclusive time aggregate per stage path; failures are counted."""
    timer = StageTimer()
    seen: list[str] = []
    timer.on_top_level = lambda path, info: seen.append(path)

    async def inner() -> int:
        return 1

    def boom() -> None:
        raise ValueError("x")

    wrapped_inner, wrapped_boom = timer.wrap("inner", inner), timer.wrap("boom", boom)

    async def outer() -> int:
        with pytest.raises(ValueError):
            wrapped_boom()
        return await wrapped_inner()

    assert await timer.wrap("outer", outer)() == 1
    assert set(timer.stages) == {"outer", "outer > inner", "outer > boom"}
    assert timer.stages["outer > boom"]["errors"] == 1
    assert timer.stages["outer"]["self_seconds"] <= timer.stages["outer"]["seconds"]
    assert seen == ["outer > boom", "outer > inner", "outer"]


async def test_cross_module_calls_are_attributed(session: AsyncSession, stats: SqlStats) -> None:
    """The writer's internal notification call and its SQL land under the right stage path."""
    user = await _new_user(session)
    problem = await _new_problem(session, user)
    submission = await _submit(session, user, problem, Verdict.AC, _WHEN)
    timer = stats.timer
    assert timer is not None
    targets = select_targets(
        ("shared.services.arena_badge", "shared.services.arena_notification_service"),
        "shared.services.arena_badges",
        minimal=False,
    )
    names = {name for name, _ in targets.values()}
    assert {"_notify_awards", "create_arena_notifications", "load_user_attempts"} <= names
    assert not names & {"as_utc", "timezone_name", "_submissions_before"}
    install(timer, targets)
    try:
        writer = sys.modules["shared.services.arena_badge_writer"]
        desired = {(user, ArenaBadge.HELLO_WORLD): submission}
        counts = await writer.apply_badge_awards(session, desired, full_reconcile=False)
        await writer.apply_badge_awards(session, desired, full_reconcile=True, scope_user_ids={user})
    finally:
        assert uninstall() > 0
    assert counts.inserted == 1
    # Results are running totals across calls, as a batched pass makes one per batch.
    assert timer.results["apply_badge_awards"] == {"inserted": 1, "reanchored": 0, "revoked": 0}
    path = "apply_badge_awards > _insert_missing > _notify_awards > create_arena_notifications"
    assert path in timer.stages
    assert any(entry["stage"] == path for entry in stats.by_fingerprint.values())
    assert sys.modules["shared.services.arena_badge_writer"].apply_badge_awards is apply_badge_awards


def test_rss_readers(tmp_path: Path) -> None:
    """RSS comes from /proc; a missing file reads as zero."""
    assert read_rss_kb() > 0
    assert read_rss_kb("VmHWM") >= read_rss_kb()
    assert read_rss_kb(status_path=tmp_path / "missing") == 0


@pytest.mark.parametrize(
    ("returncode", "limit", "before", "after", "expected"),
    [
        (0, None, 0, 0, "ok"),
        (2, None, 0, 0, "error"),
        (-9, None, 3, 4, "oom"),
        (-9, None, 3, 3, "killed_by_signal:9"),
        (-9, None, None, None, "killed_by_signal:9"),
        (-9, "timeout", 0, 0, "timeout"),
        (-9, "rss_limit", 0, 1, "rss_limit"),
    ],
)
def test_outcomes_are_classified_from_evidence(
    returncode: int, limit: str | None, before: int | None, after: int | None, expected: str
) -> None:
    """A SIGKILL is OOM only with a new cgroup oom_kill."""
    assert classify(returncode, limit, before, after) == expected


def test_cgroup_oom_counter(tmp_path: Path) -> None:
    """The counter is read from the process's cgroup v2 memory.events."""
    proc = tmp_path / "cgroup"
    proc.write_text("0::/bench.slice\n", encoding="utf-8")
    (tmp_path / "root" / "bench.slice").mkdir(parents=True)
    (tmp_path / "root" / "bench.slice" / "memory.events").write_text("low 0\noom 2\noom_kill 1\n", encoding="utf-8")
    assert cgroup_oom_kills(proc, tmp_path / "root") == 1
    assert cgroup_oom_kills(tmp_path / "missing", tmp_path / "root") is None


@pytest.mark.parametrize(
    ("code", "kwargs", "expected"),
    [
        ("import time; time.sleep(30)", {"timeout": 1.5, "max_rss_kb": 10**9}, "timeout"),
        (
            "import time; x = bytearray(300 * 2**20); time.sleep(30)",
            {"timeout": 60, "max_rss_kb": 100_000},
            "rss_limit",
        ),
        ("import os; os.kill(os.getpid(), 9)", {"timeout": 60, "max_rss_kb": 10**9}, "killed_by_signal:9"),
        ("raise SystemExit(2)", {"timeout": 60, "max_rss_kb": 10**9}, "error"),
    ],
)
async def test_supervisor_enforces_limits(tmp_path: Path, code: str, kwargs: dict[str, float], expected: str) -> None:
    """Declared limits kill the child and are reported as such."""
    result = await supervise(
        [sys.executable, "-c", code], cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, stderr=tmp_path / "err", **kwargs
    )
    assert result.outcome == expected


def test_partial_side_file_survives_a_kill(tmp_path: Path) -> None:
    """Stages and statement failures written before a kill are still reported."""
    side = tmp_path / "run.side.jsonl"
    lines = [
        {"type": "meta", "origin": "x"},
        {"type": "stage", "path": "compute_badge_awards > fetch_ac_events", "seconds": 1.0},
        {"type": "sql_error", "params": 40_000, "error": "InterfaceError: too many arguments"},
    ]
    side.write_text("\n".join(json.dumps(line) for line in lines) + '\n{"type": "stage", "pa', encoding="utf-8")
    folded = read_side_file(side)
    assert folded["result"] is None
    assert [stage["path"] for stage in folded["stages"]] == ["compute_badge_awards > fetch_ac_events"]
    assert folded["sql_errors"][0]["params"] == 40_000
