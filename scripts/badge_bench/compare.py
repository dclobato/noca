#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exact comparison of two runs that started from the same state.

Two kinds of checks, each a diff category:

* **Per run** (the writer's contract, against that run's own "before"): badges
  held before and after keep their row ``id`` and ``awarded_at``; historical
  notifications are untouched; each user with newly inserted badges gets exactly
  one new notification whose ``source_ref`` is the smallest inserted badge id and
  whose ``context.badges`` lists exactly the inserted badges.
* **Across runs**: the ledger ``(user_id, badge) -> submission_id``, the identity
  of survivors, the streak columns, the new notifications by
  ``(user, kind, title, message, target_url, context)`` -- ids and timestamps of
  new rows may differ -- and the cycle-state row.

Runs whose "before" digests differ are not compared at all: a difference could
then come from the starting state rather than from the code.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from typing import Any

State = dict[str, list[dict[str, str | None]]]


class _Diffs:
    """Counts per category plus a bounded list of examples."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.counts: Counter[str] = Counter()
        self.examples: dict[str, list[Any]] = defaultdict(list)

    def add(self, category: str, example: Any) -> None:
        self.counts[category] += 1
        if len(self.examples[category]) < self.limit:
            self.examples[category].append(example)


def _context(raw: str | None) -> Any:
    """Parse a notification context, keeping list order (badge order is part of the contract)."""
    return json.loads(raw) if raw else None


def _by_key(rows: list[dict[str, str | None]], *fields: str) -> dict[tuple[str | None, ...], dict[str, str | None]]:
    return {tuple(row[f] for f in fields): row for row in rows}


def _new_notifications(run: dict[str, Any]) -> list[dict[str, str | None]]:
    before_ids = {row["id"] for row in run["before"]["notifications"]}
    return [row for row in run["after"]["notifications"] if row["id"] not in before_ids]


def check_run(label: str, run: dict[str, Any], diffs: _Diffs) -> None:
    """Check one run against its own starting state."""
    before, after = run["before"], run["after"]
    before_badges = _by_key(before["badges"], "user_id", "badge")
    after_badges = _by_key(after["badges"], "user_id", "badge")
    for key, row in after_badges.items():
        old = before_badges.get(key)
        if old is not None and (old["id"], old["awarded_at"]) != (row["id"], row["awarded_at"]):
            diffs.add(f"identity:{label}", {"key": key, "before": old, "after": row})
    after_notes = {row["id"]: row for row in after["notifications"]}
    for row in before["notifications"]:
        if after_notes.get(row["id"]) != row:
            diffs.add(f"historical_notification:{label}", {"before": row, "after": after_notes.get(row["id"])})
    before_ids = {row["id"] for row in before["badges"]}
    inserted: dict[str | None, list[dict[str, str | None]]] = defaultdict(list)
    for row in after["badges"]:
        if row["id"] not in before_ids:
            inserted[row["user_id"]].append(row)
    notified: dict[str | None, list[dict[str, str | None]]] = defaultdict(list)
    for row in _new_notifications(run):
        notified[row["user_id"]].append(row)
    for user_id in sorted(set(inserted) | set(notified), key=str):
        notes, rows = notified.get(user_id, []), inserted.get(user_id, [])
        if len(notes) != 1 or not rows:
            diffs.add(
                f"notification_count:{label}", {"user_id": user_id, "notifications": len(notes), "inserted": len(rows)}
            )
            continue
        note = notes[0]
        if note["source_ref"] != min(str(row["id"]) for row in rows):
            diffs.add(f"source_ref:{label}", {"user_id": user_id, "source_ref": note["source_ref"]})
        listed = (_context(note["context"]) or {}).get("badges")
        if sorted(listed or []) != sorted(str(row["badge"]) for row in rows):
            diffs.add(f"notification_badges:{label}", {"user_id": user_id, "context": listed})


def _cross(a: dict[str, Any], b: dict[str, Any], diffs: _Diffs) -> None:
    """Compare the outcomes of two runs."""
    a_badges = _by_key(a["after"]["badges"], "user_id", "badge")
    b_badges = _by_key(b["after"]["badges"], "user_id", "badge")
    before_ids = {row["id"] for row in a["before"]["badges"]}
    for key in sorted(set(a_badges) | set(b_badges), key=str):
        left, right = a_badges.get(key), b_badges.get(key)
        if left is None or right is None or left["submission_id"] != right["submission_id"]:
            diffs.add(
                "ledger", {"key": key, "a": left and left["submission_id"], "b": right and right["submission_id"]}
            )
        elif (left["id"] in before_ids or right["id"] in before_ids) and (left["id"], left["awarded_at"]) != (
            right["id"],
            right["awarded_at"],
        ):
            diffs.add("survivor_identity", {"key": key, "a": left, "b": right})
    a_ratings, b_ratings = _by_key(a["after"]["ratings"], "user_id"), _by_key(b["after"]["ratings"], "user_id")
    for key in sorted(set(a_ratings) | set(b_ratings), key=str):
        if a_ratings.get(key) != b_ratings.get(key):
            diffs.add("ratings", {"user_id": key, "a": a_ratings.get(key), "b": b_ratings.get(key)})

    def content(rows: list[dict[str, str | None]]) -> Counter[str]:
        fields = ("user_id", "notification_kind", "title", "message", "target_url")
        return Counter(
            json.dumps([*(row[f] for f in fields), _context(row["context"]), row["read_at"]], sort_keys=True)
            for row in rows
        )

    a_notes, b_notes = content(_new_notifications(a)), content(_new_notifications(b))
    for item in sorted(set(a_notes) | set(b_notes)):
        if a_notes[item] != b_notes[item]:
            diffs.add("notifications", {"notification": json.loads(item), "a": a_notes[item], "b": b_notes[item]})
    if a["after"]["cycle_state"] != b["after"]["cycle_state"]:
        diffs.add("cycle_state", {"a": a["after"]["cycle_state"], "b": b["after"]["cycle_state"]})


def compare_runs(a: dict[str, Any], b: dict[str, Any], *, limit: int = 20) -> dict[str, Any]:
    """Compare two snapshot pairs; ``equal`` is True only with zero diffs in every category."""
    diffs = _Diffs(limit)
    if a["before_digest"] != b["before_digest"]:
        diffs.add("initial_state", {"a": a["before_digest"], "b": b["before_digest"]})
        return {"equal": False, "counts": dict(diffs.counts), "examples": dict(diffs.examples)}
    check_run("a", a, diffs)
    check_run("b", b, diffs)
    _cross(a, b, diffs)
    summary = {
        "badges_after": len(a["after"]["badges"]),
        "new_notifications": len(_new_notifications(a)),
        "ratings": len(a["after"]["ratings"]),
    }
    return {"equal": not diffs.counts, "counts": dict(diffs.counts), "examples": dict(diffs.examples), **summary}
