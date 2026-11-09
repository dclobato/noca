#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
shared/services/scoreboard_cache.py

Scoreboard cache key helpers shared by the web layer and the autojudge worker.

Both runtimes need to invalidate the scoreboard cache when a new verdict is
produced. Centralizing the key logic here ensures both sides always use the
same keys.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any

from shared.services.contest_report_cache import invalidate_contest_report_cache

logger = logging.getLogger(__name__)

_PREFIX = "scoreboard"

#: Scoreboard snapshot schema version embedded in every snapshot key.
#: At release, bump once through bump-version if the snapshot changes shape or meaning.
SNAPSHOT_VERSION = 2


def scoreboard_snapshot_prefix(contest_id: str) -> str:
    """Key prefix shared by every scoreboard snapshot of one contest."""
    return f"{_PREFIX}:v{SNAPSHOT_VERSION}:{contest_id}:"


def scoreboard_full_key(contest_id: str) -> str:
    """Cache key for the admin/judge view (all submissions visible)."""
    return f"{_PREFIX}:{contest_id}:full"


def scoreboard_public_key(contest_id: str) -> str:
    """Cache key for the public/team view (frozen after stop_updating_scoreboard)."""
    return f"{_PREFIX}:{contest_id}:public"


def scoreboard_frozen_key(contest_id: str) -> str:
    """Legacy frozen key, retained for cleanup but never read by the service."""
    return f"{_PREFIX}:{contest_id}:frozen"


def scoreboard_final_key(contest_id: str) -> str:
    """Legacy final key, retained for cleanup but never read by the service."""
    return f"{_PREFIX}:{contest_id}:final"


def scoreboard_snapshot_key(
    contest_id: str,
    view: str,
    phase: str,
    generation: str,
    *,
    start_time: datetime,
    duration_minutes: int,
    freeze_minutes: int,
    wa_penalty: int,
    accept_pe: bool,
    ce_adds_penalty: bool,
    released: bool,
) -> str:
    """Key snapshots by policy and the existing contest-result generation.

    Generation rotation avoids scanning Valkey on every verdict. Old data
    expires naturally, including a computation racing an invalidation.
    """
    policy = [
        start_time.isoformat(),
        duration_minutes,
        freeze_minutes,
        wa_penalty,
        accept_pe,
        ce_adds_penalty,
        released,
    ]
    fingerprint = hashlib.sha256(json.dumps(policy).encode()).hexdigest()[:16]
    return f"{scoreboard_snapshot_prefix(contest_id)}{view}:{phase}:{fingerprint}:{generation}"


async def invalidate_scoreboard_cache(valkey: Any, contest_id: str) -> None:
    """Invalidate current snapshots and retire legacy live/final entries. Best-effort.

    Accepts any object with an async ``delete(*keys)`` method — works with
    both ``shared.services.valkey_service.ValkeyRuntime`` and a raw
    ``valkey.asyncio.Valkey`` client.

    Args:
        valkey: A ValkeyRuntime instance or raw async Valkey client.
        contest_id: The contest UUID string whose cache should be cleared.
    """
    try:
        await valkey.delete(
            scoreboard_full_key(contest_id), scoreboard_public_key(contest_id), scoreboard_final_key(contest_id)
        )
    except Exception as exc:
        logger.warning(
            f"Scoreboard cache for contest 'contest_id' invalidation failed (best-effort, ignored): {str(exc)}"
        )
    await invalidate_contest_report_cache(valkey, contest_id)


async def invalidate_contest_result_caches(valkey: Any, contest_id: str) -> None:
    """Invalidate scoreboard snapshots and rotate the report generation."""
    await invalidate_scoreboard_cache(valkey, contest_id)
