#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""End to end on a real PostgreSQL: the owned mode against the single-transaction mode (#323).

One seed, two runs through the orchestrator and the supervised runner child: the
caller-commits pass and the rating worker's owned cycle, paged small. Both end in
the same state, and the owned report carries every transaction of the cycle, in
the order it ran, with ``pass_total`` their sum. The same "try, then skip"
contract as ``test_badge_bench_postgresql`` applies, with its fixture.
"""

from __future__ import annotations

import math
import os

import pytest

from scripts.badge_bench import dbops, snapshot
from scripts.badge_bench.compare import compare_runs
from scripts.badge_bench.orchestrate import Bench, Limits, generate, run
from scripts.badge_bench.procs import resolve_tree
from scripts.badge_bench.scenarios import DEFAULT_NOW, scenario
from scripts.badge_bench.steps import PAGE_EMPTY
from tests.scripts.test_badge_bench_postgresql import bench  # noqa: F401

pytestmark = [pytest.mark.real_db, pytest.mark.slow]

_USERS = 60
_BATCH = 10


async def test_the_owned_cycle_matches_the_single_transaction_and_reports_each_transaction(
    bench: Bench,  # noqa: F811
) -> None:
    rid = f"o{os.getpid()}"
    seed_db = f"noca_bench_{rid}_seed"
    tree = resolve_tree(None, None, bench.out_dir / "worktrees")
    limits = Limits(timeout_seconds=600, max_rss_kb=4 * 1024 * 1024)
    created: list[str] = []
    admin = await dbops.connect(bench.admin)
    try:
        await generate(
            bench,
            scenario("coverage", submissions=4_000, users=_USERS),
            seed=13,
            now=DEFAULT_NOW,
            seed_db=seed_db,
            tree=tree,
            ledger="prime",
            limits=limits,
            replace=False,
        )
        created.append(seed_db)
        reports = {}
        for name, mode, instrument in (
            ("single", "single", "full"),
            ("owned", "owned", "full"),
            ("owned_min", "owned", "minimal"),
        ):
            reports[name] = await run(
                bench,
                seed_db=seed_db,
                tree=tree,
                label=f"{rid}_{name}",
                now=None,
                instrument=instrument,
                capture_sql=False,
                limits=limits,
                keep=False,
                overrides=(f"arena_badge_reconcile.USER_BATCH={_BATCH}",),
                mode=mode,
            )
        assert {name: report["outcome"] for name, report in reports.items()} == dict.fromkeys(reports, "ok")
        single_snapshot = snapshot.load(bench.out_dir / f"{rid}_single.snapshot.json.gz")
        for name in ("owned", "owned_min"):
            compared = compare_runs(single_snapshot, snapshot.load(bench.out_dir / f"{rid}_{name}.snapshot.json.gz"))
            assert compared["equal"], (name, compared["counts"])

        owned, single = reports["owned"], reports["single"]
        assert (owned["mode"], single["mode"], single["transactions"]) == ("owned", "single", [])
        result = owned["result"]
        steps = [record["step"] for record in owned["transactions"]]
        pages = result["cycle"]["pages"]
        assert pages >= math.ceil(_USERS / 2 / _BATCH), "paged small, so several pages"
        assert steps == [
            "lock",
            "claim",
            "staging",
            *["page"] * pages,
            PAGE_EMPTY,
            "completion",
            "release_drop",
            "release_unlock",
        ]
        assert all(record["outcome"] == "commit" for record in owned["transactions"])
        isolation = {record["step"]: record["isolation"] for record in owned["transactions"]}
        assert isolation == {
            "lock": "READ COMMITTED",
            "claim": "READ COMMITTED",
            "staging": "REPEATABLE READ",
            "page": "REPEATABLE READ",
            PAGE_EMPTY: "REPEATABLE READ",
            "completion": "READ COMMITTED",
            "release_drop": "READ COMMITTED",
            "release_unlock": "READ COMMITTED",
        }
        assert result["release"]["result"] == "returned"
        seconds = result["seconds"]
        assert seconds["pass_total"] == pytest.approx(sum(r["seconds"] for r in owned["transactions"]), abs=1e-3)
        assert seconds["api_elapsed"] >= seconds["pass_total"] > 0
        assert result["transactions"]["count"] == len(steps), "the side file holds every transaction"
        split = owned["phases"]
        assert (split["staging"], split["pages"], split["full_pass"]) == (
            seconds["staging"],
            seconds["pages"],
            seconds["pass_total"],
        )
        assert 0 <= split["range_staging"] <= split["staging"]
        # Committed counts, in both instrumentation levels, are what the snapshots show was written.
        written = {name: single["coverage"][name] for name in ("inserted", "reanchored", "revoked")}
        before_ids = {row["id"] for row in single_snapshot["before"]["badges"]}
        awarded = {row["user_id"] for row in single_snapshot["after"]["badges"] if row["id"] not in before_ids}
        assert single["result"]["write_counts"] == written
        for name in ("owned", "owned_min"):
            assert reports[name]["coverage"] == single["coverage"]
            counts = reports[name]["result"]["write_counts"]
            assert {key: counts[key] for key in written} == written, name
            assert counts["notified"] == len(awarded) > 0, name
        assert reports["owned_min"]["result"]["attempted_write_counts"] == dict.fromkeys(written), "not timed"
    finally:
        for name in created:
            await dbops.drop_database(admin, bench.gate, name)
        await admin.close()
