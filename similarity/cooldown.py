#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""In-memory cooldown of groupers the loop must not select again for a while.

A grouper stays due in the database until a result is published, so a grouper
whose result cannot be accepted (a contract breach by the engine, or a stale
selection) would be chosen again on every poll. The cooldown keeps the loop from
spinning on it while the groupers behind it keep being processed.

Nothing here is persisted: a restart forgets it, which is the intended retry.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

MAX_COOLDOWN_SECONDS = 3600.0


@dataclass(slots=True)
class _Entry:
    """The state of one cooled-down key."""

    until: float
    strikes: int


class Cooldown:
    """Bounded exponential holds, keyed by an opaque string."""

    def __init__(
        self,
        base_seconds: float,
        *,
        cap_seconds: float = MAX_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create an empty cooldown.

        Args:
            base_seconds: The first hold, and the unit the next ones double.
            cap_seconds: The longest hold.
            clock: A monotonic clock in seconds.
        """
        self._base = base_seconds
        self._cap = max(cap_seconds, base_seconds)
        self._clock = clock
        self._entries: dict[str, _Entry] = {}

    def hold(self, key: str, *, escalate: bool = True) -> float:
        """Hold a key for a while.

        Args:
            key: The key to hold.
            escalate: True doubles the previous hold of the same key, up to the
                cap. False holds for the base duration and keeps the key's
                strike count, for a condition that is not a repeated fault.

        Returns:
            The duration of the hold, in seconds.
        """
        entry = self._entries.get(key)
        strikes = 0 if entry is None else entry.strikes
        delay = min(self._base * (2**strikes), self._cap) if escalate else self._base
        self._entries[key] = _Entry(until=self._clock() + delay, strikes=strikes + 1 if escalate else strikes)
        return delay

    def release(self, key: str) -> None:
        """Forget a key, for example after it was finally published."""
        self._entries.pop(key, None)

    def is_cooling(self, key: str) -> bool:
        """Return whether a key is currently held."""
        entry = self._entries.get(key)
        return entry is not None and entry.until > self._clock()

    def count_with_prefix(self, prefix: str) -> int:
        """Return how many currently held keys start with a prefix.

        An expired entry is not counted but is kept, so the next hold of the
        same key continues from its strike count instead of starting over.

        Args:
            prefix: The leading part of the keys to count.

        Returns:
            The number of held keys that start with ``prefix``.
        """
        now = self._clock()
        return sum(1 for key, entry in self._entries.items() if key.startswith(prefix) and entry.until > now)
