#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Query plans of the dominant statements, and removal of benchmark databases."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import dbops
from .orchestrate import Bench, db_name


def _decode(value: Any) -> Any:
    """Undo the JSON encoding of captured bind parameters."""
    if isinstance(value, dict) and "__datetime__" in value:
        return datetime.fromisoformat(value["__datetime__"])
    if isinstance(value, dict) and "__date__" in value:
        return date.fromisoformat(value["__date__"])
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


async def explain(bench: Bench, *, seed_db: str, captures: Path, label: str, top: int) -> Path:
    """Run ``EXPLAIN (ANALYZE, BUFFERS)`` for captured statements on a fresh clone.

    Each statement runs inside a transaction that is rolled back, so the plans of
    writing statements are real but leave nothing behind; the clone is dropped
    afterwards anyway.

    Returns:
        The path of the written plans file.
    """
    entries = json.loads(captures.read_text(encoding="utf-8"))[:top]
    clone = db_name(f"{label}_explain")
    admin = await dbops.connect(bench.admin)
    try:
        await dbops.clone_database(admin, bench.gate, seed_db, clone)
    finally:
        await admin.close()
    plans = []
    try:
        conn = await dbops.connect(bench.admin, clone)
        try:
            for entry in entries:
                transaction = conn.transaction()
                await transaction.start()
                try:
                    rows = await conn.fetch(
                        "EXPLAIN (ANALYZE, BUFFERS) " + entry["sql"], *(_decode(p) for p in entry["params"])
                    )
                    plan = "\n".join(row[0] for row in rows)
                except Exception as exc:  # noqa: BLE001 -- a plan that cannot run is reported, not fatal
                    plan = f"EXPLAIN failed: {type(exc).__name__}: {exc}"
                finally:
                    await transaction.rollback()
                plans.append({"fingerprint": entry["fingerprint"], "stage": entry["stage"], "plan": plan})
        finally:
            await conn.close()
    finally:
        admin = await dbops.connect(bench.admin)
        try:
            await dbops.drop_database(admin, bench.gate, clone)
        finally:
            await admin.close()
    out = bench.out_dir / f"{label}.plans.json"
    out.write_text(json.dumps(plans, indent=2) + "\n", encoding="utf-8")
    return out


async def cleanup(bench: Bench, *, names: list[str], all_marked: bool) -> list[str]:
    """Drop the named (or all marked) benchmark databases; never an unmarked one.

    Returns:
        The databases dropped.
    """
    admin = await dbops.connect(bench.admin)
    dropped: list[str] = []
    try:
        marked, refused = await dbops.list_databases(admin, bench.gate)
        for name in refused:
            bench.say(f"leaving {name}: not a marked benchmark database")
        for name in marked if all_marked else names:
            await dbops.drop_database(admin, bench.gate, name)  # the gate refuses unknown names
            dropped.append(name)
    finally:
        await admin.close()
    return dropped
