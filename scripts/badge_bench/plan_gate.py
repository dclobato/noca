#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The access gate of one page's history read, from its ``EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON)`` (#322).

A page read is page-proportional only if every scan of ``arena_submissions`` and
``arena_submission_judgments`` reads only the page's rows. Neither "no sequential
scan" nor "an index on the key" proves that: an index scan can walk the whole
table, and a condition that merely names the key (``IS NOT NULL``) restricts
nothing. So every scan of those two tables, at any depth, must:

1. be an index or bitmap scan -- a sequential scan fails, parallel or not;
2. have, in its index condition and with no ``OR`` anywhere in it, a conjunct
   that is exactly a page-derived equality on the table's page key (``user_id``
   for submissions, ``submission_id`` for judgments). What counts as one is
   decided, failing closed, by :mod:`badge_bench.plan_provenance`: a literal or
   bound parameter holding only page keys, or a reference traced through the
   plan's outputs to the page's users or to a passing submissions scan's ``id``;
3. for a correlated equality, run no more loops than the page has keys;
4. return, over all loops, no more rows than the page has in that table;
5. examine no more rows than that either.

``Actual Rows`` is a per-loop average printed to two decimals, so check 4 compares
rows x loops with ``page rows + ROUNDING x loops``. ``Rows Removed by Filter`` and
``Rows Removed by Index Recheck`` are per-loop averages printed as whole numbers,
each rounded on its own, so check 5 takes each one's lower bound (``- WHOLE``,
not below zero) separately and adds them to the returned rows' lower bound
(``- ROUNDING``). That still rejects gross whole-table work and never treats
removed rows as zero. A scan that cannot be classified fails.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from .plan_provenance import conjuncts, restricts, submission_references, user_references

# Largest error of rows x loops when the per-loop average has two decimals.
ROUNDING = 0.005
# Largest error per loop of a counter printed as a whole number.
WHOLE = 0.5

PAGE_KEYS = {"arena_submissions": "user_id", "arena_submission_judgments": "submission_id"}
_SEQUENTIAL = frozenset({"Seq Scan"})
_INDEXED = frozenset({"Index Scan", "Index Only Scan", "Bitmap Heap Scan"})
# Conditions carry the page's literal ids; the record keeps this much of each.
_SHOWN = 240


@dataclass(frozen=True)
class Page:
    """What a page is: its users, its submissions, and its rows per page table."""

    user_ids: frozenset[str]
    submission_ids: frozenset[str]
    rows: dict[str, int]
    # The bound values of a prepared execution (``"$1"`` -> value); a generic plan
    # shows parameters where a custom or literal plan shows the values.
    params: dict[str, Any] | None = None

    def keys(self, table: str) -> frozenset[str]:
        """Return the page's key values for ``table``."""
        return self.user_ids if table == "arena_submissions" else self.submission_ids


def walk(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield ``node`` and every node below it, depth first."""
    yield node
    for child in node.get("Plans", ()):
        yield from walk(child)


def _condition(node: dict[str, Any]) -> str:
    """Return the index condition of a scan: its own, or its bitmap index children's."""
    parts = [node.get("Index Cond") or "", node.get("Recheck Cond") or ""]
    if node["Node Type"] == "Bitmap Heap Scan":
        parts += [child.get("Index Cond") or "" for child in walk(node) if child is not node]
    return " AND ".join(part for part in parts if part)


def _index(node: dict[str, Any]) -> str | None:
    """Return the index a scan uses: its own, or its bitmap index children's."""
    if node["Node Type"] != "Bitmap Heap Scan":
        return node.get("Index Name")
    names = [child["Index Name"] for child in walk(node) if child is not node and child.get("Index Name")]
    return ", ".join(names) or None


def _shown(text: str) -> str:
    """Return ``text`` cut to a readable length, saying how long it was."""
    return text if len(text) <= _SHOWN else f"{text[:_SHOWN]}... ({len(text):,} chars)"


def scans(plan: dict[str, Any], *, full: bool = False) -> list[dict[str, Any]]:
    """Return every scan of the page tables in ``plan`` (one EXPLAIN JSON root), with its work.

    Args:
        plan: One ``EXPLAIN (ANALYZE, FORMAT JSON)`` root.
        full: Keep each condition whole, for the gate; the record cuts it.
    """
    found = []
    for node in walk(plan["Plan"]):
        table = node.get("Relation Name")
        if table not in PAGE_KEYS:
            continue
        loops = node.get("Actual Loops", 0)
        found.append(
            {
                "table": table,
                "alias": node.get("Alias") or table,
                "node": node["Node Type"],
                "parallel": bool(node.get("Parallel Aware")),
                "index": _index(node),
                "condition": _condition(node) if full else _shown(_condition(node)),
                "filter": node.get("Filter"),
                "loops": loops,
                "per_loop_rows": node.get("Actual Rows", 0),
                "rows": round(node.get("Actual Rows", 0) * loops, 2),
                "removed_by_filter_per_loop": node.get("Rows Removed by Filter", 0),
                "removed_by_recheck_per_loop": node.get("Rows Removed by Index Recheck", 0),
                "outputs": node.get("Output") or [],
            }
        )
    return found


def _examined_at_least(scan: dict[str, Any]) -> float:
    """Return a lower bound of the rows a scan examined: each rounded counter at its own lower bound."""
    returned = max(scan["per_loop_rows"] - ROUNDING, 0.0)
    filtered = max(scan["removed_by_filter_per_loop"] - WHOLE, 0.0)
    rechecked = max(scan["removed_by_recheck_per_loop"] - WHOLE, 0.0)
    return (returned + filtered + rechecked) * scan["loops"]


def _reasons(scan: dict[str, Any], page: Page, references: set[tuple[str, str]]) -> list[str]:
    """Return why one scan is not restricted to the page; empty when it is."""
    table, key = scan["table"], PAGE_KEYS[scan["table"]]
    label = f"{scan['node']} on {table}" + (f" using {scan['index']}" if scan["index"] else "")
    if scan["node"] in _SEQUENTIAL:
        return [f"{label}: sequential scan"]
    if scan["node"] not in _INDEXED:
        return [f"{label}: unrecognized scan"]
    reasons = []
    condition = scan["condition"]
    params = page.params or {}
    sides = conjuncts(condition, key, scan["alias"])
    kinds = {restricts(side, page.keys(table), params, references) for side in sides} - {None}
    if re.search(r"\bOR\b", condition):
        reasons.append(f"{label}: an OR in the index condition can widen it past the page")
    elif not kinds:
        reasons.append(f"{label}: no page-derived equality on {key}")
    if kinds == {"correlated"} and scan["loops"] > len(page.keys(table)):
        reasons.append(f"{label}: {scan['loops']:,} loops for {len(page.keys(table)):,} page keys")
    bound = page.rows[table]
    if scan["rows"] > bound + ROUNDING * scan["loops"]:
        reasons.append(f"{label}: {scan['rows']:,.0f} rows, the page has {bound:,}")
    examined = _examined_at_least(scan)
    if examined > bound:
        reasons.append(f"{label}: examined at least {examined:,.0f} rows, the page has {bound:,}")
    return reasons


def gate(plan: dict[str, Any], page: Page) -> list[str]:
    """Return why one page's plan is not restricted to the page; empty when it passes.

    Submissions scans are judged first: a judgments scan may be restricted by the
    ``id`` of a submissions scan only if that scan passed.

    Args:
        plan: One ``EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON)`` root of the page statement.
        page: The page's users, submissions, rows per table, and bound parameters.

    Returns:
        One reason per failing check of each scan.
    """
    found = scans(plan, full=True)
    users = user_references(plan, page.user_ids, page.params or {})
    reasons, passed = [], []
    for scan in (s for s in found if s["table"] == "arena_submissions"):
        failed = _reasons(scan, page, users)
        reasons += failed
        if not failed:
            passed.append(scan)
    submissions = submission_references(plan, passed)
    for scan in (s for s in found if s["table"] == "arena_submission_judgments"):
        reasons += _reasons(scan, page, submissions)
    return reasons


def spills(plan: dict[str, Any]) -> list[str]:
    """Return the sorts and hashes of ``plan`` that went to disk."""
    found = []
    for node in walk(plan["Plan"]):
        if node.get("Sort Space Type") == "Disk":
            found.append(f"{node['Node Type']} {node.get('Sort Method')} {node.get('Sort Space Used')} kB")
        if node.get("Hash Batches", 1) > 1:
            found.append(f"Hash {node['Hash Batches']} batches")
    return found


def summary(plan: dict[str, Any], page: Page) -> dict[str, Any]:
    """Return one plan's record: time, JIT, buffers, scans, spills and the gate."""
    root = plan["Plan"]
    reasons = gate(plan, page)
    return {
        "rows": root.get("Actual Rows", 0) * root.get("Actual Loops", 1),
        "execution_ms": plan.get("Execution Time"),
        "jit_ms": plan.get("JIT", {}).get("Timing", {}).get("Total"),
        "buffers": {
            key: root.get(key, 0)
            for key in (
                "Shared Hit Blocks",
                "Shared Read Blocks",
                "Local Hit Blocks",
                "Local Read Blocks",
                "Temp Read Blocks",
                "Temp Written Blocks",
            )
        },
        "scans": scans(plan),
        "spills": spills(plan),
        "gate": "pass" if not reasons else "fail",
        "reasons": reasons,
    }
