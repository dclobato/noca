#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Lightweight presence checks and atomic persistent string publication."""

from __future__ import annotations

import logging

import valkey.asyncio as aivalkey

from shared.services.valkey_service.errors import is_recoverable_valkey_error

logger = logging.getLogger(__name__)


async def key_exists_with_client(client: aivalkey.Valkey | None, key: str) -> bool | None:
    """Check key presence without fetching its value; None means unavailable."""
    if client is None:
        return None
    try:
        return bool(await client.exists(key))
    except Exception as exc:
        if is_recoverable_valkey_error(exc):
            logger.warning("Valkey key-presence lookup failed")
            return None
        raise


async def publish_strings_with_client(client: aivalkey.Valkey | None, values: dict[str, str]) -> bool:
    """Atomically publish persistent strings with MSET.

    Args:
        client: Runtime-owned client, or None when unavailable.
        values: Keys and values that must be published together.

    Returns:
        True on publication; False on a recoverable storage outage.
    """
    if client is None:
        return False
    try:
        return bool(await client.mset(values))
    except Exception as exc:
        if is_recoverable_valkey_error(exc):
            logger.warning("Valkey atomic multi-key publication failed")
            return False
        raise
