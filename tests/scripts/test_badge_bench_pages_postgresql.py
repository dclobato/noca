#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``explain-pages`` on a real PostgreSQL: every page, from the requested tree, left behind clean (#322).

Follows the benchmark's "try, then skip" contract through the shared ``bench``
fixture. The pages are forced small (``USER_BATCH=7``) so several exist, and the
tool must explain each of them, in order, covering every user once; the clone
goes and the seed's state is untouched. The child refuses a ``shared`` imported
from another tree, and the command refuses a label that names an acceptance report.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from scripts.badge_bench import dbops, snapshot
from scripts.badge_bench import pages as pages_module
from scripts.badge_bench.orchestrate import Bench, Limits, generate
from scripts.badge_bench.page_plans import _counters, _plan, regime, sql_literal
from scripts.badge_bench.pages import explain_pages
from scripts.badge_bench.plan_gate import Page, gate, scans, summary, walk
from scripts.badge_bench.plan_provenance import submission_references
from scripts.badge_bench.procs import BENCH_PATH, REPO_ROOT, ChildResult, resolve_tree
from scripts.badge_bench.safety import AdminTarget, BenchGate
from scripts.badge_bench.scenarios import DEFAULT_NOW, scenario
from tests.scripts.test_badge_bench_postgresql import bench  # noqa: F401 -- the shared fixture

pytestmark = [pytest.mark.real_db, pytest.mark.slow]

LIMITS = Limits(timeout_seconds=600, max_rss_kb=4 * 1024 * 1024)
BATCH_7 = "arena_badge_reconcile.USER_BATCH=7"


async def _visited_users(bench: Bench, seed_db: str) -> int:  # noqa: F811
    """Return the users a full pass pages through: those with a submission or a badge."""
    conn = await dbops.connect(bench.admin, seed_db)
    try:
        return await conn.fetchval(
            "SELECT count(*) FROM arena_users u WHERE EXISTS (SELECT 1 FROM arena_submissions s WHERE s.user_id = u.id)"
            " OR EXISTS (SELECT 1 FROM arena_user_badges b WHERE b.user_id = u.id)"
        )
    finally:
        await conn.close()


async def _state_digest(bench: Bench, seed_db: str) -> str:  # noqa: F811
    conn = await dbops.connect(bench.admin, seed_db)
    try:
        return snapshot.digest(await snapshot.capture(conn))
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def seed(bench: Bench) -> AsyncIterator[str]:  # noqa: F811
    """A small random-ledger seed, dropped afterwards."""
    seed_db = f"noca_bench_p{os.getpid()}_seed"
    tree = resolve_tree(None, None, bench.out_dir / "worktrees")
    await generate(
        bench,
        scenario("coverage", submissions=4_000, users=60),
        seed=12,
        now=DEFAULT_NOW,
        seed_db=seed_db,
        tree=tree,
        ledger="random",
        limits=LIMITS,
        replace=False,
    )
    try:
        yield seed_db
    finally:
        admin = await dbops.connect(bench.admin)
        try:
            await dbops.drop_database(admin, bench.gate, seed_db)
        finally:
            await admin.close()


async def test_every_page_is_explained_in_order_and_nothing_is_left(bench: Bench, seed: str) -> None:  # noqa: F811
    rid = f"p{os.getpid()}"
    tree = resolve_tree(None, None, bench.out_dir / "worktrees")
    users = await _visited_users(bench, seed)
    before = await _state_digest(bench, seed)
    result = await explain_pages(
        bench, seed_db=seed, tree=tree, label=f"{rid}_pages", limits=LIMITS, overrides=(BATCH_7,)
    )
    assert result["outcome"] == "ok"
    assert result["complete"]
    assert result["meta"]["user_batch"] == 7
    assert result["meta"]["plan_cache_mode"]
    assert result["pages_expected"] == result["pages_explained"] == math.ceil(users / 7) > 6
    pages = result["pages"]
    assert [page["index"] for page in pages] == list(range(len(pages)))
    assert sum(page["users"] for page in pages) == users
    assert all(a["last_user"] < b["first_user"] for a, b in zip(pages, pages[1:], strict=False))
    # Every page was captured completely, as one light unit at the default interval size.
    assert result["meta"]["read_range_rows"] == 20_000 and result["meta"]["read_ranges"] == 0
    assert result["units"] == {"light": len(pages)} and result["pages_refused"] == []
    _assert_captured(pages)
    units = [unit for page in pages for unit in page["units"]]
    # Every unit has a prepared verdict and a separate literal diagnostic.
    assert all(unit["prepared"]["scans"] and unit["literal"]["regime"] == "literal" for unit in units)
    assert all(unit["prepared"]["regime"] in ("custom", "generic") for unit in units)
    # The full pages reuse one prepared statement past its first five custom executions.
    executions = Counter(unit["prepared"]["statement"] for unit in units)
    assert max(executions.values()) > 5
    assert max(unit["prepared"]["execution"] for unit in units) == max(executions.values())
    assert Path(result["meta"]["origin"]).is_relative_to(tree.path)
    assert result["tree"]["sha"] == tree.sha
    assert result["diagnostic"]
    assert (bench.out_dir / f"{rid}_pages.pages.json").exists()
    admin = await dbops.connect(bench.admin)
    try:
        names = {row["datname"] for row in await admin.fetch("SELECT datname FROM pg_database")}
    finally:
        await admin.close()
    assert f"noca_bench_{rid}_pages" not in names  # the clone is gone
    assert await _state_digest(bench, seed) == before  # and the seed is untouched


def _assert_captured(pages: list[dict[str, Any]]) -> None:
    """Every page captured all its units, and its units partition its rows."""
    for page in pages:
        capture = page["capture"]
        assert capture["status"] == "complete", capture
        assert capture["units_expected"] == capture["units_captured"] == len(page["units"]) > 0
        assert [unit["ordinal"] for unit in page["units"]] == list(range(len(page["units"])))
        for table in ("arena_submissions", "arena_submission_judgments"):
            assert sum(unit["unit_rows"][table] for unit in page["units"]) == page["page_rows"][table]
        assert page["records"] == page["page_rows"]["arena_submissions"]


async def test_heavy_users_are_explained_unit_by_unit(bench: Bench, seed: str) -> None:  # noqa: F811
    """With small intervals and metadata batches, every interval of every heavy user is captured and explained."""
    rid = f"p{os.getpid()}_units"
    tree = resolve_tree(None, None, bench.out_dir / "worktrees")
    overrides = (BATCH_7, "arena_badge_read_ranges.READ_RANGE_ROWS=20", "arena_badge_read_ranges.RANGE_BATCH=2")
    result = await explain_pages(bench, seed_db=seed, tree=tree, label=rid, limits=LIMITS, overrides=overrides)
    assert result["outcome"] == "ok" and result["complete"], result.get("error")
    meta = result["meta"]
    assert (meta["read_range_rows"], meta["range_batch"]) == (20, 2) and meta["read_ranges"] > 0
    assert meta["range_staging_seconds_diagnostic"] is not None
    pages = result["pages"]
    _assert_captured(pages)
    assert result["units"]["heavy"] > result["units"].get("light", 0) > 0
    assert result["metadata_batches"] > len(pages), "pages with more starts than one batch fetch several"
    assert len(result["statements"]) == 2, "the light and the interval reads are prepared separately"
    heavy = [unit for page in pages for unit in page["units"] if unit["kind"] == "heavy"]
    assert all(unit["users"] == 1 for unit in heavy)
    assert any(unit["lo"] is None for unit in heavy) and any(unit["hi"] is None for unit in heavy)
    assert sum(page["capture"]["metadata_batches"] for page in pages) == result["metadata_batches"]


async def test_a_failed_child_never_reports_an_earlier_runs_pages(
    bench: Bench,  # noqa: F811
    seed: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale, passing stream is left under the label; the next child fails before writing anything."""
    label = f"p{os.getpid()}_stale"
    stale = {"type": "page", "index": 0, "users": 1, "prepared": {"gate": "pass", "regime": "custom"}}
    lines = [{"type": "meta", "pages": 1}, stale, {"type": "done"}]
    (bench.out_dir / f"{label}.pages.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\n")

    async def fails_to_start(*_args: Any, **_kwargs: Any) -> ChildResult:
        return ChildResult(outcome="error", returncode=1, seconds=0.1, peak_rss_kb=0)

    monkeypatch.setattr(pages_module, "supervise", fails_to_start)
    tree = resolve_tree(None, None, bench.out_dir / "worktrees")
    result = await explain_pages(bench, seed_db=seed, tree=tree, label=label, limits=LIMITS)
    assert (result["complete"], result["partial"], result["gate"]) == (False, True, "fail")
    assert result["pages_explained"] == 0
    assert not (bench.out_dir / f"{label}.pages.jsonl").exists()


async def test_a_real_generic_plan_is_gated_by_its_bound_values(bench: Bench, seed: str) -> None:  # noqa: F811
    """A generic plan shows parameters; only page values bound to them pass. Forced in this test session only."""
    conn = await dbops.connect(bench.admin, seed)
    try:
        ids = [row["id"] for row in await conn.fetch("SELECT id FROM arena_users ORDER BY id LIMIT 3")]
        submissions = await conn.fetch("SELECT id FROM arena_submissions WHERE user_id = ANY($1::text[])", ids)
        # This test connection only: a generic plan, and an index path even on a small table.
        await conn.execute("SET plan_cache_mode = force_generic_plan")
        await conn.execute("SET enable_seqscan = off")
        await conn.execute(
            "PREPARE page_probe AS SELECT id FROM arena_submissions"
            " WHERE user_id IN ($1::VARCHAR, $2::VARCHAR, $3::VARCHAR)"
        )
        before = await _counters(conn, "page_probe")
        literals = ", ".join(sql_literal(value) for value in ids)
        raw = await conn.fetchval(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE page_probe({literals})")
        after = await _counters(conn, "page_probe")
    finally:
        await conn.close()
    assert regime(before, after) == "generic"
    plan = _plan(raw)
    rows = {"arena_submissions": len(submissions), "arena_submission_judgments": 0}
    bound = {f"${i}": value for i, value in enumerate(ids, start=1)}
    assert "$1" in json.dumps(plan)  # the generic plan shows the parameters
    on_page = Page(frozenset(ids), frozenset(), rows, bound)
    assert [scan["table"] for scan in summary(plan, on_page)["scans"]] == ["arena_submissions"]
    assert gate(plan, on_page) == []
    off_page = Page(frozenset(ids), frozenset(), rows, {**bound, "$3": "intruder"})
    assert gate(plan, off_page) != []


def test_the_child_refuses_shared_from_another_tree(tmp_path: Path) -> None:
    """``--expect-tree`` names a tree that ``PYTHONPATH`` does not provide, so it must not run."""
    out = tmp_path / "pages.jsonl"
    env = {**os.environ, "PYTHONPATH": f"{REPO_ROOT}:{BENCH_PATH}"}
    args = ["--now", DEFAULT_NOW.isoformat(), "--out", str(out), "--expect-tree", str(tmp_path)]
    done = subprocess.run([sys.executable, "-m", "badge_bench.page_plans", *args], env=env, cwd=REPO_ROOT, check=False)
    assert done.returncode == 2
    assert "not from the tree under test" in out.read_text(encoding="utf-8")


async def test_a_label_of_an_acceptance_report_is_refused(tmp_path: Path) -> None:
    admin = AdminTarget("nobody", "localhost", 5432, "postgres")
    bench = Bench(admin, BenchGate(admin, "noca"), tmp_path)  # noqa: F811 -- refused before any connection
    (tmp_path / "s1m_a.report.json").write_text("{}", encoding="utf-8")
    tree = resolve_tree(None, None, tmp_path / "worktrees")
    with pytest.raises(FileExistsError, match="acceptance report"):
        await explain_pages(bench, seed_db="noca_bench_s1m_seed", tree=tree, label="s1m_a", limits=Limits(60, 1))


_PRUNED = (
    "SELECT s.source_hash FROM (SELECT a.id, a.source_hash FROM arena_submissions a"
    " WHERE a.user_id = {user} OFFSET 0) s WHERE s.id <> ''"
)
_REORDERED = (
    "SELECT s.source_hash, s.id FROM (SELECT a.id, a.source_hash FROM arena_submissions a"
    " WHERE a.user_id = {user} OFFSET 0) s"
)
_JOINED = (
    "SELECT j.id FROM (SELECT a.id, a.source_hash FROM arena_submissions a WHERE a.user_id = {user} OFFSET 0) s"
    " CROSS JOIN LATERAL (SELECT id FROM arena_submission_judgments WHERE submission_id = s.id OFFSET 0) j"
)
# The filter on the subquery's output keeps its Subquery Scan in the plan.
_THROUGH = _JOINED + " WHERE s.id <> ''"


async def _verbose(bench: Bench, seed_db: str, query: str) -> tuple[dict[str, Any], Page]:  # noqa: F811
    """Explain ``query`` for the first user with a submission, read-only and rolled back."""
    conn = await dbops.connect(bench.admin, seed_db)
    try:
        user = await conn.fetchval("SELECT user_id FROM arena_submissions ORDER BY user_id LIMIT 1")
        own = frozenset(
            row["id"] for row in await conn.fetch("SELECT id FROM arena_submissions WHERE user_id = $1", user)
        )
        judged = await conn.fetchval(
            "SELECT count(*) FROM arena_submission_judgments WHERE submission_id = ANY($1::text[])", list(own)
        )
        async with conn.transaction():
            await conn.execute("SET LOCAL enable_seqscan = off")  # index paths even on a small seed
            raw = await conn.fetchval(f"EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON) {query.format(user=sql_literal(user))}")
    finally:
        await conn.close()
    rows = {"arena_submissions": len(own), "arena_submission_judgments": judged}
    return _plan(raw), Page(frozenset({user}), own, rows)


def _has_subquery_scan(plan: dict[str, Any]) -> bool:
    return any(node["Node Type"] == "Subquery Scan" for node in walk(plan["Plan"]))


@pytest.mark.parametrize("query", [_PRUNED, _REORDERED], ids=["pruned", "reordered"])
async def test_real_subquery_projections_never_lend_an_id(bench: Bench, seed: str, query: str) -> None:  # noqa: F811
    """Review 2913 (F12): only the submissions scan's own ``id`` is a submission id, whatever the subquery prints."""
    plan, page = await _verbose(bench, seed, query)
    assert _has_subquery_scan(plan)
    passed = [scan for scan in scans(plan, full=True) if scan["table"] == "arena_submissions"]
    assert submission_references(plan, passed) == {("a", "id")}


async def test_a_real_judgments_scan_through_a_subquery_fails_closed(bench: Bench, seed: str) -> None:  # noqa: F811
    plan, page = await _verbose(bench, seed, _THROUGH)
    assert _has_subquery_scan(plan)
    reasons = gate(plan, page)
    assert any(r.endswith("no page-derived equality on submission_id") for r in reasons), reasons


async def test_a_real_judgments_scan_on_the_submissions_own_id_passes(bench: Bench, seed: str) -> None:  # noqa: F811
    """With a plain pass-through, PostgreSQL removes the subquery and the scan references ``a.id`` itself."""
    plan, page = await _verbose(bench, seed, _JOINED)
    assert not _has_subquery_scan(plan)
    assert gate(plan, page) == []
