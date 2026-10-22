#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Give the seed database a realistic starting ledger.

Production runs the full pass over a ledger that is *mostly right*: most rows are
unchanged, a few are new, re-anchored or revoked. The default ``prime`` mode
reproduces that: the reference pass runs once on the seed (at ``now - 1 day``) and
its result is then perturbed deterministically --

* some rows deleted (the measured pass re-inserts them and notifies),
* some rows moved to another submission of the same user (re-anchored in place),
* some users given a badge they do not earn (revoked),
* some streak columns reset, some historical notifications marked read.

If priming fails at a scale (the reference pass itself is what is measured), the
``random`` fallback builds a cruder ledger in SQL alone. Every choice hashes row ids
with the seed, so the same seed yields the same starting state.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .scenarios import ScenarioParams


def _bucket(column: str, salt: str) -> str:
    """Return a SQL expression mapping ``column`` to a stable 0..99 bucket."""
    return f"((('x' || substr(md5({column} || '{salt}'), 1, 7))::bit(28)::int) % 100)"


async def perturb_primed(conn: Any, params: ScenarioParams, seed: int) -> dict[str, int]:
    """Perturb the ledger the priming pass produced; return how many rows each step touched."""
    s = int(seed)
    touched: dict[str, int] = {}
    status = await conn.execute(
        f"DELETE FROM arena_user_badges WHERE {_bucket('id', f'{s}d')} < {int(params.ledger_delete_pct)}"
    )
    touched["deleted"] = int(status.split()[-1])
    status = await conn.execute(
        f"""
        UPDATE arena_user_badges b SET submission_id = (
            SELECT s.id FROM arena_submissions s
            WHERE s.user_id = b.user_id AND s.id <> b.submission_id
            ORDER BY s.created_at DESC, s.id DESC LIMIT 1)
        WHERE {_bucket("b.id", f"{s}r")} < {int(params.ledger_reanchor_pct)}
          AND EXISTS (SELECT 1 FROM arena_submissions s WHERE s.user_id = b.user_id AND s.id <> b.submission_id)
        """
    )
    touched["reanchored"] = int(status.split()[-1])
    touched["stale"] = await _stale(conn, params, s)
    status = await conn.execute(
        "UPDATE arena_user_ratings SET current_streak = 0, longest_streak = 0, last_ac_date = NULL "
        f"WHERE {_bucket('user_id', f'{s}k')} < 20"
    )
    touched["ratings_reset"] = int(status.split()[-1])
    status = await conn.execute(
        f"UPDATE arena_notifications SET read_at = created_at + interval '1 hour' WHERE {_bucket('id', f'{s}n')} < 50"
    )
    touched["notifications_read"] = int(status.split()[-1])
    return touched


async def _stale(conn: Any, params: ScenarioParams, s: int) -> int:
    """Give a bucket of users badges they do not earn, anchored to their first submission."""
    total = 0
    for badge, salt in (("strike365", f"{s}s"), ("cleancode", f"{s}c")):
        status = await conn.execute(
            f"""
            INSERT INTO arena_user_badges (id, user_id, badge, submission_id, awarded_at, created_at)
            SELECT md5(u.id || '{salt}')::uuid::text, u.id, '{badge}', first.id,
                   first.created_at, first.created_at
            FROM arena_users u
            JOIN LATERAL (
                SELECT s.id, s.created_at FROM arena_submissions s WHERE s.user_id = u.id
                ORDER BY s.created_at, s.id LIMIT 1) first ON true
            WHERE {_bucket("u.id", salt)} < {int(params.ledger_stale_pct)}
            ON CONFLICT (user_id, badge) DO NOTHING
            """
        )
        total += int(status.split()[-1])
    return total


async def random_ledger(conn: Any, params: ScenarioParams, seed: int, now: datetime) -> dict[str, int]:
    """Build a starting ledger without a priming pass (fallback for scales the reference cannot prime).

    HELLO_WORLD rows anchored to each sampled user's *latest* submission (usually
    the wrong anchor, so re-anchored; revoked for users without an AC) plus the
    stale rows of :func:`perturb_primed`, and the cycle-state row a previous full
    pass would have left.
    """
    s = int(seed)
    status = await conn.execute(
        f"""
        INSERT INTO arena_user_badges (id, user_id, badge, submission_id, awarded_at, created_at)
        SELECT md5(u.id || '{s}h')::uuid::text, u.id, 'helloworld', last.id, last.created_at, last.created_at
        FROM arena_users u
        JOIN LATERAL (
            SELECT s.id, s.created_at FROM arena_submissions s WHERE s.user_id = u.id
            ORDER BY s.created_at DESC, s.id DESC LIMIT 1) last ON true
        WHERE {_bucket("u.id", f"{s}h")} < 60
        """
    )
    touched = {"hello_world": int(status.split()[-1]), "stale": await _stale(conn, params, s)}
    previous = now - timedelta(days=1)
    await conn.execute(
        "INSERT INTO arena_badge_cycle_state (id, last_processed_at, last_reconciled_at, updated_at) "
        "VALUES ('singleton', $1, $1, $1) ON CONFLICT (id) DO NOTHING",
        previous,
    )
    return touched
