#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Capture the state a badge pass may change: ledger, streaks, notifications, cycle row.

Each run snapshots its clone twice, *before* and *after* the pass. The comparator
uses the "before" digest to prove that two runs started from the same state, and
the "before" rows to check identity preservation and untouched historical
notifications. Snapshots are gzip JSON files with values as strings, sorted, so
they diff and hash deterministically.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

SECTIONS: dict[str, str] = {
    "badges": "SELECT id, user_id, badge, submission_id, awarded_at FROM arena_user_badges ORDER BY user_id, badge",
    "ratings": (
        "SELECT user_id, current_streak, longest_streak, last_ac_date FROM arena_user_ratings ORDER BY user_id"
    ),
    "notifications": (
        "SELECT id, user_id, notification_kind, title, message, target_url, source_ref, context::text AS context, "
        "read_at, created_at FROM arena_notifications ORDER BY id"
    ),
    "cycle_state": (
        "SELECT id, last_processed_at, last_reconciled_at, updated_at FROM arena_badge_cycle_state ORDER BY id"
    ),
}


def _text(value: Any) -> str | None:
    """Render a column value as a stable string (None stays None)."""
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def capture(conn: Any) -> dict[str, list[dict[str, str | None]]]:
    """Read every section from a benchmark database."""
    state: dict[str, list[dict[str, str | None]]] = {}
    for section, query in SECTIONS.items():
        state[section] = [{key: _text(value) for key, value in row.items()} for row in await conn.fetch(query)]
    return state


def digest(state: dict[str, list[dict[str, str | None]]]) -> str:
    """Return a SHA-256 of the canonical JSON of ``state``."""
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def save(path: Path, before: dict[str, Any], after: dict[str, Any], meta: dict[str, Any]) -> None:
    """Write one run's snapshot pair."""
    payload = {"meta": meta, "before_digest": digest(before), "before": before, "after": after}
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, sort_keys=True)


def load(path: Path) -> dict[str, Any]:
    """Read a snapshot pair written by :func:`save`."""
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        result: dict[str, Any] = json.load(handle)
    return result
