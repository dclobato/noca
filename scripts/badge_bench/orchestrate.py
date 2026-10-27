#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The benchmark workflows: generate a seed, run a pass on a clone, explain, clean up.

Every database touched goes through :mod:`dbops` and therefore through the gate.
A run never writes to its seed: it clones it, migrates the clone with the tree under
test, snapshots it, runs the pass in a supervised child process, snapshots again,
writes the report and drops the clone.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import dbops, snapshot
from .generate_load import load_corpus, row_counts
from .ledger import perturb_primed, random_ledger
from .procs import REPO_ROOT, Tree, git, pythonpath, run_alembic, supervise
from .report import contention, host_info, phases, postgres_info, read_side_file, versions, write_json
from .safety import AdminTarget, BenchGate, child_env, resolve_password
from .scenarios import ScenarioParams


@dataclass(frozen=True)
class Limits:
    """Declared operational limits of one runner child."""

    timeout_seconds: float = 7200.0
    max_rss_kb: int = 10 * 1024 * 1024


@dataclass
class Bench:
    """What every workflow needs: the admin target, its gate, and where outputs go."""

    admin: AdminTarget
    gate: BenchGate
    out_dir: Path

    @property
    def password(self) -> str | None:
        """Password for children, from libpq's mechanisms; never printed."""
        return resolve_password(admin=self.admin)

    def say(self, message: str) -> None:
        """Print progress (credential-free by construction)."""
        print(f"[badge-bench] {message}", flush=True)


def db_name(label: str) -> str:
    """Return the clone database name for a run label."""
    return "noca_bench_" + re.sub(r"[^a-z0-9_]", "_", label.lower())[:40]


def tree_info(tree: Tree) -> dict[str, Any]:
    """Return the JSON description of a tree."""
    return {"path": str(tree.path), "sha": tree.sha, "dirty": list(tree.dirty)}


async def _runner(
    bench: Bench,
    tree: Tree,
    database: str,
    label: str,
    now: datetime,
    *,
    instrument: str,
    capture: Path | None,
    limits: Limits,
    overrides: tuple[str, ...] = (),
    mode: str = "single",
) -> dict[str, Any]:
    """Run the pass on ``database`` in a supervised child; return the folded evidence."""
    side_path = bench.out_dir / f"{label}.side.jsonl"
    side_path.unlink(missing_ok=True)
    command = [
        sys.executable,
        "-m",
        "badge_bench.runner",
        "--now",
        now.isoformat(),
        "--side-file",
        str(side_path),
        "--expect-tree",
        str(tree.path),
        "--instrument",
        instrument,
        "--mode",
        mode,
    ]
    if capture is not None:
        command += ["--capture-sql", str(capture)]
    for override in overrides:
        command += ["--override", override]
    env = child_env(bench.admin, database, bench.password, pythonpath(tree))
    child = await supervise(
        command,
        cwd=tree.path,
        env=env,
        stderr=bench.out_dir / f"{label}.stderr.log",
        timeout=limits.timeout_seconds,
        max_rss_kb=limits.max_rss_kb,
    )
    folded = read_side_file(side_path)
    if child.outcome == "error" and folded["error"] is None:
        folded["error"] = {"error": f"child exited {child.returncode} without an error line"}
    step = max(1, len(child.samples) // 300)
    return {
        "outcome": child.outcome,
        "returncode": child.returncode,
        "wall_seconds": child.seconds,
        "parent_peak_rss_kb": child.peak_rss_kb,
        "rss_samples": child.samples[::step],
        **folded,
    }


async def generate(
    bench: Bench,
    params: ScenarioParams,
    *,
    seed: int,
    now: datetime,
    seed_db: str,
    tree: Tree,
    ledger: str,
    limits: Limits,
    replace: bool,
) -> dict[str, Any]:
    """Create, migrate, load and prime a seed database; write ``<seed_db>.generation.json``."""
    admin = await dbops.connect(bench.admin)
    try:
        if replace and seed_db in (await dbops.list_databases(admin, bench.gate))[0]:
            await dbops.drop_database(admin, bench.gate, seed_db)
        await dbops.create_database(admin, bench.gate, seed_db)
        pg = await postgres_info(admin)
    finally:
        await admin.close()
    log = bench.out_dir / f"{seed_db}.alembic.log"
    migrate_seconds = run_alembic(tree, child_env(bench.admin, seed_db, bench.password, pythonpath(tree)), log)
    bench.say(f"migrated {bench.admin.describe(seed_db)} in {migrate_seconds:.1f}s; generating {params.name}")
    conn = await _open(bench, seed_db)
    try:
        loaded = await load_corpus(conn, params, seed, now)
    finally:
        await conn.close()
    bench.say(f"loaded {loaded['counts']['arena_submissions']} submissions in {loaded['seconds']:.1f}s")
    prime = None
    if ledger == "prime":
        prime = await _runner(
            bench,
            tree,
            seed_db,
            f"{seed_db}_prime",
            now - timedelta(days=1),
            instrument="minimal",
            capture=None,
            limits=limits,
        )
        bench.say(f"priming pass: {prime['outcome']}")
    conn = await _open(bench, seed_db)
    try:
        if prime is not None and prime["outcome"] == "ok":
            touched, mode = await perturb_primed(conn, params, seed), "prime"
        else:
            touched, mode = await random_ledger(conn, params, seed, now), "random"
        await conn.execute("ANALYZE")
        counts = await row_counts(conn)
    finally:
        await conn.close()
    payload = {
        "seed_db": seed_db,
        "scenario": params.as_dict(),
        "seed": seed,
        "now": now.isoformat(),
        "tree": tree_info(tree),
        "tool": tool_info(),
        "migrate_seconds": round(migrate_seconds, 3),
        "generation_seconds": loaded["seconds"],
        "counts": counts,
        "ledger": {"mode": mode, "touched": touched},
        "prime": prime,
        "host": host_info(),
        "versions": versions(),
        "postgres": pg,
    }
    write_json(bench.out_dir / f"{seed_db}.generation.json", payload)
    return payload


async def _contention(bench: Bench, database: str) -> dict[str, Any]:
    """Return the host load and the server's other active backends right now."""
    admin = await dbops.connect(bench.admin)
    try:
        return await contention(admin, database)
    finally:
        await admin.close()


async def _open(bench: Bench, database: str) -> Any:
    """Open a connection to a benchmark database after the gate accepted it."""
    admin = await dbops.connect(bench.admin)
    try:
        await bench.gate.check(admin, database, exists=True)
    finally:
        await admin.close()
    return await dbops.connect(bench.admin, database)


async def run(
    bench: Bench,
    *,
    seed_db: str,
    tree: Tree,
    label: str,
    now: datetime | None,
    instrument: str,
    capture_sql: bool,
    limits: Limits,
    keep: bool,
    overrides: tuple[str, ...] = (),
    mode: str = "single",
) -> dict[str, Any]:
    """Run one measured pass on a fresh clone of ``seed_db``; write report and snapshot.

    ``overrides`` (``module.CONSTANT=value``) are applied in the runner before the
    pass, to vary batch and chunk sizes without changing the tree under test.
    ``mode`` is ``single`` (the caller-commits transaction) or ``owned`` (the
    rating worker's cycle, committed page by page; #323).
    """
    generation = json.loads((bench.out_dir / f"{seed_db}.generation.json").read_text(encoding="utf-8"))
    now = now or datetime.fromisoformat(generation["now"])
    clone = db_name(label)
    admin = await dbops.connect(bench.admin)
    try:
        await dbops.clone_database(admin, bench.gate, seed_db, clone)
        pg = await postgres_info(admin)
    finally:
        await admin.close()
    try:
        env = child_env(bench.admin, clone, bench.password, pythonpath(tree))
        migrate_seconds = run_alembic(tree, env, bench.out_dir / f"{label}.alembic.log")
        conn = await _open(bench, clone)
        try:
            before = await snapshot.capture(conn)
        finally:
            await conn.close()
        capture = bench.out_dir / f"{label}.sql.json" if capture_sql else None
        bench.say(f"running {label} on {bench.admin.describe(clone)} with {tree.sha[:12]} ({mode}, {instrument})")
        load_before = await _contention(bench, clone)
        evidence = await _runner(
            bench,
            tree,
            clone,
            label,
            now,
            instrument=instrument,
            capture=capture,
            limits=limits,
            overrides=overrides,
            mode=mode,
        )
        load_after = await _contention(bench, clone)
        conn = await _open(bench, clone)
        try:
            after = await snapshot.capture(conn)
            counts = await row_counts(conn)
        finally:
            await conn.close()
    finally:
        if not keep:
            admin = await dbops.connect(bench.admin)
            try:
                await dbops.drop_database(admin, bench.gate, clone)
            finally:
                await admin.close()
    meta = {"label": label, "seed_db": seed_db, "tree": tree_info(tree), "now": now.isoformat()}
    snapshot.save(bench.out_dir / f"{label}.snapshot.json.gz", before, after, meta)
    report = {
        **meta,
        "tool": tool_info(),
        "instrument": instrument,
        "mode": mode,
        "overrides": list(overrides),
        "contention": {"before": load_before, "after": load_after},
        "seed": generation["seed"],
        "scenario": generation["scenario"],
        "generation": {k: generation[k] for k in ("counts", "ledger", "generation_seconds")},
        "counts_after": counts,
        "migrate_seconds": round(migrate_seconds, 3),
        "limits": {"timeout_seconds": limits.timeout_seconds, "max_rss_kb": limits.max_rss_kb},
        "host": host_info(),
        "versions": versions(),
        "postgres": pg,
        "coverage": coverage(before, after),
        "phases": phases(evidence.get("result")),
        "read_ranges": (evidence.get("result") or {}).get("read_ranges"),  # K and staged starts (#322)
        **evidence,
    }
    write_json(bench.out_dir / f"{label}.report.json", report)
    bench.say(f"{label}: {evidence['outcome']}")
    return report


def coverage(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Return holders per badge and how many rows the pass inserted, re-anchored and revoked."""
    from shared.enumerations import ArenaBadge

    held = {(row["user_id"], row["badge"]): row for row in before["badges"]}
    now_held = {(row["user_id"], row["badge"]): row for row in after["badges"]}
    holders = {badge.value: 0 for badge in ArenaBadge}
    for _, badge in now_held:
        holders[str(badge)] = holders.get(str(badge), 0) + 1
    moved = sum(
        1 for key, row in now_held.items() if key in held and held[key]["submission_id"] != row["submission_id"]
    )
    return {
        "holders": holders,
        "badges_without_holders": sorted(badge for badge, count in holders.items() if not count),
        "inserted": sum(1 for key in now_held if key not in held),
        "reanchored": moved,
        "revoked": sum(1 for key in held if key not in now_held),
    }


def tool_info() -> dict[str, Any]:
    """Return the SHA of the benchmark tool itself (this repository)."""
    dirty = git("status", "--porcelain", "--", "scripts/badge_bench", "scripts/bench_badge_reconcile.py")
    return {"sha": git("rev-parse", "HEAD", cwd=REPO_ROOT), "dirty": bool(dirty), "date": date.today().isoformat()}
