#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``explain-pages``: the plan of every page's history read, and its access gate (#322).

Diagnostic, never acceptance. It clones the seed through the gate, migrates the
clone with the tree under test, and runs :mod:`badge_bench.page_plans` in a
supervised child with that tree first on ``PYTHONPATH`` -- the same isolation as
``run``, so a before/after pair explains two different checkouts, and the output
records which. The child stages the pass, explains and gates every page on one
connection, rolled back; this side totals the result and drops the clone.

A page's verdict is its **prepared** plan's -- the bound statement reused as in
production, custom or generic as PostgreSQL chose. Its literal plan is reported
beside it and never stands in for it. The run passes only if the child succeeded,
reported no error, and every page was explained and passed; anything less is kept
as partial, failing evidence. The raw stream is cleared before each launch, so a
child that fails to start cannot leave an earlier run's pages behind.

The output is ``<label>.pages.json``. It is marked diagnostic, and the command
refuses a label that already names an acceptance report, so diagnostic timings
never sit where an acceptance result is expected.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from . import dbops
from .orchestrate import Bench, Limits, _contention, db_name, tool_info, tree_info
from .plan_gate import ROUNDING
from .procs import Tree, pythonpath, run_alembic, supervise
from .report import postgres_info, write_json
from .safety import child_env


def read_pages(path: Path) -> dict[str, Any]:
    """Fold the child's JSON lines into ``{"meta", "pages", "done", "error"}``; a cut line is skipped."""
    folded: dict[str, Any] = {"meta": None, "pages": [], "done": False, "error": None}
    if not path.exists():
        return folded
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = entry.pop("type", None)
        if kind == "page":
            folded["pages"].append(entry)
        elif kind == "meta":
            folded["meta"] = entry
        elif kind == "done":
            folded["done"] = True
        elif kind == "error":
            folded["error"] = entry
    return folded


def evaluate(folded: dict[str, Any], outcome: str) -> dict[str, Any]:
    """Total the child's per-page verdicts.

    A page's verdict is its prepared gate, which the child gives only to a page
    captured completely with every read unit passing; a page without one fails.
    The run is complete only if the child ended ``ok`` with no error record and
    every page, in order, was explained; it passes only if it is complete and no
    page failed.

    Args:
        folded: The child's stream, from :func:`read_pages`.
        outcome: The supervised child's outcome (``ok``, ``error``, ``timeout``...).
    """
    pages = []
    keys = ("index", "first_user", "last_user", "users", "page_rows", "records", "capture", "units")
    for page in folded["pages"]:
        prepared = page.get("prepared") or {}
        verdict = prepared.get("gate") or "fail"
        record = {key: page.get(key) for key in keys}
        pages.append(record | {"gate": verdict, "prepared": prepared, "literal": page.get("literal")})
    expected = (folded["meta"] or {}).get("pages")
    explained = [p["index"] for p in pages] == list(range(len(pages))) and expected == len(pages)
    complete = outcome == "ok" and folded["error"] is None and folded["done"] and explained
    failing = [page["index"] for page in pages if page["gate"] != "pass"]
    units = [unit for page in pages for unit in page["units"] or ()]
    statements: dict[str, Counter[str]] = {}
    for unit in units:
        statements.setdefault(unit["prepared"]["statement"], Counter())[unit["prepared"]["regime"]] += 1
    regimes = {str(unit["prepared"]["regime"]) for unit in units} or {
        str((page["prepared"] or {}).get("regime")) for page in pages
    }
    return {
        "complete": complete,
        "partial": not complete,
        "pages_expected": expected,
        "pages_explained": len(pages),
        "pages_failing": failing,
        "pages_refused": [page["index"] for page in pages if (page["capture"] or {}).get("status") != "complete"],
        "units": dict(Counter(unit["kind"] for unit in units)),
        "units_failing": sum(unit["prepared"]["gate"] != "pass" for unit in units),
        "statements": {name: dict(counts) for name, counts in sorted(statements.items())},
        "metadata_batches": sum((page["capture"] or {}).get("metadata_batches", 0) for page in pages),
        "regimes": sorted(regimes),
        "gate": "pass" if complete and not failing else "fail",
        "rounding_allowance_per_loop": ROUNDING,
        "pages": pages,
    }


async def explain_pages(
    bench: Bench,
    *,
    seed_db: str,
    tree: Tree,
    label: str,
    limits: Limits,
    now: datetime | None = None,
    overrides: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Explain every page of a full pass on a fresh clone of ``seed_db``; write ``<label>.pages.json``.

    Raises:
        FileExistsError: When ``label`` already names an acceptance report.
    """
    if (bench.out_dir / f"{label}.report.json").exists():
        raise FileExistsError(f"{label!r} names an acceptance report; explain-pages writes diagnostics only")
    generation = json.loads((bench.out_dir / f"{seed_db}.generation.json").read_text(encoding="utf-8"))
    now = now or datetime.fromisoformat(generation["now"])
    clone = db_name(label)
    admin = await dbops.connect(bench.admin)
    try:
        await dbops.clone_database(admin, bench.gate, seed_db, clone)
        pg = await postgres_info(admin)
    finally:
        await admin.close()
    raw = bench.out_dir / f"{label}.pages.jsonl"
    raw.unlink(missing_ok=True)  # an earlier run's pages must never be read as this one's
    try:
        env = child_env(bench.admin, clone, bench.password, pythonpath(tree))
        run_alembic(tree, env, bench.out_dir / f"{label}.alembic.log")
        bench.say(f"explaining every page of {label} on {bench.admin.describe(clone)} with {tree.sha[:12]}")
        load_before = await _contention(bench, clone)
        command = [sys.executable, "-m", "badge_bench.page_plans", "--now", now.isoformat(), "--out", str(raw)]
        command += ["--expect-tree", str(tree.path)]
        for override in overrides:
            command += ["--override", override]
        child = await supervise(
            command,
            cwd=tree.path,
            env=env,
            stderr=bench.out_dir / f"{label}.stderr.log",
            timeout=limits.timeout_seconds,
            max_rss_kb=limits.max_rss_kb,
        )
        load_after = await _contention(bench, clone)
    finally:
        admin = await dbops.connect(bench.admin)
        try:
            await dbops.drop_database(admin, bench.gate, clone)
        finally:
            await admin.close()
    folded = read_pages(raw)
    result = {
        "diagnostic": "EXPLAIN (ANALYZE, BUFFERS) of every page's history read; never an acceptance timing",
        "label": label,
        "seed_db": seed_db,
        "now": now.isoformat(),
        "tree": tree_info(tree),
        "tool": tool_info(),
        "outcome": child.outcome,
        "meta": folded["meta"],
        "error": folded["error"],
        "postgres": pg,
        "contention": {"before": load_before, "after": load_after},
        **evaluate(folded, child.outcome),
    }
    write_json(bench.out_dir / f"{label}.pages.json", result)
    bench.say(f"{label}: {result['pages_explained']} pages, gate {result['gate']}")
    return result
