#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""End to end on a real PostgreSQL: generate, run the reference twice, compare, refuse.

Follows the suite's "try, then skip" contract: no reachable server, or a role that
cannot create databases, skips. The admin target is derived here from the test
environment's ``NOCA_DB_*`` -- the tool itself never does that. Database names
carry the process id, so parallel workers never collide, and every database the
test creates is dropped in ``finally``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

from scripts.badge_bench import dbops, snapshot
from scripts.badge_bench.compare import compare_runs
from scripts.badge_bench.maintenance import cleanup
from scripts.badge_bench.orchestrate import Bench, Limits, generate, run
from scripts.badge_bench.procs import resolve_tree
from scripts.badge_bench.safety import AdminTarget, BenchGate, BenchSafetyError
from scripts.badge_bench.scenarios import DEFAULT_NOW, scenario

pytestmark = [pytest.mark.real_db, pytest.mark.slow]


@pytest_asyncio.fixture
async def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Bench]:
    """A bench on the test server, or a skip when it cannot create databases."""
    password = os.environ.get("NOCA_DB_PASSWORD", "")
    admin = AdminTarget(
        os.environ.get("NOCA_DB_USER", "noca"),
        os.environ.get("NOCA_DB_SERVER", "localhost"),
        int(os.environ.get("NOCA_DB_PORT", "5432")),
        "postgres",
    )
    monkeypatch.setenv("PGPASSWORD", password)
    try:
        conn = await asyncpg.connect(user=admin.user, host=admin.host, port=admin.port, database="postgres")
    except Exception as exc:  # noqa: BLE001 -- any connection failure means "no server for this test"
        pytest.skip(f"PostgreSQL at {admin.describe()} is unavailable: {type(exc).__name__}")
    try:
        if not await conn.fetchval("SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user"):
            pytest.skip("the test role cannot create databases")
    finally:
        await conn.close()
    yield Bench(admin, BenchGate(admin, os.environ.get("NOCA_DB_NAME")), tmp_path)


async def test_reference_twice_is_identical_and_foreign_databases_are_refused(bench: Bench) -> None:
    """Two reference runs from one seed compare equal; unmarked databases stay untouched."""
    rid = f"t{os.getpid()}"
    seed_db, foreign = f"noca_bench_{rid}_seed", f"noca_bench_{rid}_foreign"
    tree = resolve_tree(None, None, bench.out_dir / "worktrees")
    limits = Limits(timeout_seconds=600, max_rss_kb=4 * 1024 * 1024)
    admin = await dbops.connect(bench.admin)
    created: list[str] = []
    try:
        await admin.execute(f'CREATE DATABASE "{foreign}"')  # a lookalike without the marker
        params = scenario("coverage", submissions=4_000, users=60)
        generation = await generate(
            bench,
            params,
            seed=11,
            now=DEFAULT_NOW,
            seed_db=seed_db,
            tree=tree,
            ledger="prime",
            limits=limits,
            replace=False,
        )
        created.append(seed_db)
        assert generation["ledger"]["mode"] == "prime"
        assert generation["counts"]["arena_submissions"] == 4_000
        reports = []
        for label in (f"{rid}_a", f"{rid}_b"):
            reports.append(
                await run(
                    bench,
                    seed_db=seed_db,
                    tree=tree,
                    label=label,
                    now=None,
                    instrument="full",
                    capture_sql=False,
                    limits=limits,
                    keep=False,
                )
            )
        assert [report["outcome"] for report in reports] == ["ok", "ok"]
        read_ranges = reports[0]["read_ranges"]  # this tree has bounded reads; nothing here is heavy
        assert (read_ranges["read_range_rows"], read_ranges["ranges"]) == (20_000, 0)
        assert isinstance(read_ranges["count_seconds"], float) and read_ranges["count_seconds"] >= 0
        assert "count_seconds" not in (reports[0]["phases"] or {}), "a reporting overhead, not a pass phase"
        coverage = reports[0]["coverage"]
        assert coverage["badges_without_holders"] == []
        assert min(coverage["inserted"], coverage["reanchored"], coverage["revoked"]) > 0
        result = compare_runs(*(snapshot.load(bench.out_dir / f"{rid}_{s}.snapshot.json.gz") for s in "ab"))
        assert result["equal"], result["counts"]

        with pytest.raises(BenchSafetyError):
            await dbops.clone_database(admin, bench.gate, foreign, f"noca_bench_{rid}_copy")
        with pytest.raises(BenchSafetyError):
            await cleanup(bench, names=[foreign], all_marked=False)
        names = {row["datname"] for row in await admin.fetch("SELECT datname FROM pg_database")}
        assert foreign in names
        assert f"noca_bench_{rid}_copy" not in names

        # A raw search is meaningful only for a distinctive password (the CI default
        # is "test", which also names the role and appears in harmless text).
        password = os.environ.get("PGPASSWORD", "")
        distinctive = len(password) >= 8 and password not in bench.admin.user
        for path in bench.out_dir.rglob("*"):
            if path.is_file() and path.suffix != ".gz":
                content = path.read_text(encoding="utf-8", errors="replace")
                assert f":{password}@" not in content, path
                assert not distinctive or password not in content, path
    finally:
        for name in created:
            await dbops.drop_database(admin, bench.gate, name)
        await admin.execute(f'DROP DATABASE IF EXISTS "{foreign}" WITH (FORCE)')
        await admin.close()
