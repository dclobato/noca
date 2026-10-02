#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Published Valkey sets: one-round-trip membership reads and atomic replacement."""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, cast

import valkey.asyncio as aivalkey

from shared.services.valkey_service.errors import is_recoverable_valkey_error

logger = logging.getLogger(__name__)

_SADD_CHUNK_SIZE = 10_000


@dataclass(frozen=True, slots=True)
class SetMembership:
    """A published set's stamp, presence, and the membership of probed values.

    Attributes:
        stamp: Value of the stamp key published with the set, or None if absent.
        set_present: Whether the set key itself exists.
        members: One flag per probed value, in request order.
    """

    stamp: str | None
    set_present: bool
    members: list[bool]


async def read_set_membership_with_client(
    client: aivalkey.Valkey | None, set_key: str, stamp_key: str, values: Sequence[str]
) -> SetMembership | None:
    """Read a set's stamp, presence, and membership of ``values`` in one pipeline.

    Args:
        client: Runtime-owned client, or None when unavailable.
        set_key: Published set to probe.
        stamp_key: String key published atomically with the set.
        values: Nonempty candidate members.

    Returns:
        The membership snapshot, or None on a recoverable outage or malformed reply.
    """
    if client is None:
        return None
    try:
        pipe = client.pipeline(transaction=False)
        pipe.get(stamp_key)
        pipe.exists(set_key)
        pipe.smismember(set_key, list(values))
        stamp, present, members = cast(list[Any], await pipe.execute())
    except Exception as exc:
        if is_recoverable_valkey_error(exc):
            logger.warning("Valkey set-membership lookup failed: %s", exc)
            return None
        raise
    if not isinstance(members, list) or len(members) != len(values):
        logger.warning("Valkey set-membership lookup returned a malformed reply")
        return None
    return SetMembership(
        stamp=str(stamp) if stamp is not None else None,
        set_present=bool(present),
        members=[bool(int(flag)) for flag in members],
    )


async def set_cardinality_with_client(client: aivalkey.Valkey | None, set_key: str) -> int | None:
    """Return a set's size (0 when absent), or None on a recoverable outage."""
    if client is None:
        return None
    try:
        return int(await client.scard(set_key))  # type: ignore[misc]
    except Exception as exc:
        if is_recoverable_valkey_error(exc):
            logger.warning("Valkey set-cardinality lookup failed: %s", exc)
            return None
        raise


async def replace_set_with_client(
    client: aivalkey.Valkey | None,
    set_key: str,
    members: Collection[str],
    *,
    staging_key: str,
    stamp_key: str,
    stamp: str,
    staging_ttl_seconds: int,
) -> bool:
    """Fill a staging set, then atomically rename it over ``set_key`` with its stamp.

    Readers see either the previous set and stamp or the new ones, never a
    partially filled set. The staging set is filled and given its expiry in one
    transaction, so an interrupted upload leaves nothing behind and a process
    that dies before the swap leaves only a set that expires on its own.

    Args:
        client: Runtime-owned client, or None when unavailable.
        set_key: Published set to replace.
        members: Nonempty new contents.
        staging_key: Private key filled before the swap; unique per publisher.
        stamp_key: Persistent string written in the same transaction as the swap.
        stamp: Value for ``stamp_key``.
        staging_ttl_seconds: Expiry protecting against abandoned staging sets.

    Returns:
        True on publication; False on a recoverable storage outage.
    """
    if client is None:
        return False
    ordered = list(members)
    try:
        # MULTI/EXEC: a disconnect before EXEC discards the partial fill, so the
        # staging set never exists without its expiry.
        pipe = client.pipeline(transaction=True)
        pipe.delete(staging_key)
        for offset in range(0, len(ordered), _SADD_CHUNK_SIZE):
            pipe.sadd(staging_key, *ordered[offset : offset + _SADD_CHUNK_SIZE])
        pipe.expire(staging_key, staging_ttl_seconds)
        await pipe.execute()
        swap = client.pipeline(transaction=True)
        swap.rename(staging_key, set_key)
        swap.persist(set_key)
        swap.set(stamp_key, stamp)
        await swap.execute()
        return True
    except Exception as exc:
        if is_recoverable_valkey_error(exc):
            logger.warning("Valkey atomic set replacement failed: %s", exc)
            return False
        raise
