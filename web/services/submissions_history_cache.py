#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Generation-keyed history snapshots, independent of renderer content caching."""

import json
import logging
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.contest_report_cache import get_contest_report_generation
from shared.services.single_flight_cache import SingleFlightCache
from web.models import Contest
from web.services.submissions_history_report import build_submissions_history_data

logger = logging.getLogger(__name__)
TTL_SECONDS = 600
_VERSION = 6
_local: SingleFlightCache[str, dict[str, Any]] = SingleFlightCache()


def _decode(value: Any) -> dict[str, Any] | None:
    """Reject malformed or obsolete snapshots as cache misses."""
    try:
        envelope = json.loads(value)
        data = envelope["data"]
        if envelope["version"] == _VERSION and isinstance(data["rows"], list) and isinstance(data["totals"], dict):
            return cast(dict[str, Any], data)
    except KeyError, TypeError, ValueError:
        pass
    return None


async def get_submissions_history_data(session: AsyncSession, contest: Contest, valkey: Any) -> dict[str, Any]:
    """Fail open to the database if either generation or data cache is unavailable."""

    async def compute() -> dict[str, Any]:
        """Build only request-independent, JSON-compatible report data."""
        return await build_submissions_history_data(session, contest)

    generation = await get_contest_report_generation(valkey, str(contest.id)) if valkey is not None else None
    if generation is None:
        return await compute()
    key = f"noca:web:contest-report:history:v{_VERSION}:{contest.id}:{generation}"
    try:
        cached = await valkey.get(key)
    except Exception:
        logger.warning("History cache unavailable; reading PostgreSQL", exc_info=True)
        return await compute()
    if getattr(valkey, "is_available", True) is False:
        return await compute()
    if cached is not None and (data := _decode(cached)) is not None:
        return data

    async def build() -> dict[str, Any]:
        """Recheck the shared cache and publish under the captured generation only."""
        try:
            cached = await valkey.get(key)
        except Exception:
            return await compute()
        if cached is not None and (data := _decode(cached)) is not None:
            return data
        data = await compute()
        try:
            await valkey.set(key, json.dumps({"version": _VERSION, "data": data}), ex=TTL_SECONDS)
        except Exception:
            logger.warning("History cache publication failed", exc_info=True)
        return data

    data, _ = await _local.get(key, build, ttl_seconds=TTL_SECONDS)
    return data
