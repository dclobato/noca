#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Process-wide intake cooldown after judge infrastructure failures."""

from __future__ import annotations

import asyncio
import time


class OperationalCooldown:
    """Coordinate bounded intake backoff across every worker slot."""

    def __init__(self, *, base_seconds: float, maximum_seconds: float) -> None:
        self._base_seconds = base_seconds
        self._maximum_seconds = maximum_seconds
        self._consecutive_failures = 0
        self._until = 0.0

    def note_failure(self) -> float:
        """Extend the shared cooldown and return its duration in seconds."""
        self._consecutive_failures += 1
        exponent = min(self._consecutive_failures - 1, 30)
        delay = float(min(self._base_seconds * (2**exponent), self._maximum_seconds))
        self._until = max(self._until, time.monotonic() + delay)
        return delay

    def note_success(self) -> None:
        """Reset exponential backoff after a job completes successfully."""
        self._consecutive_failures = 0
        self._until = 0.0

    async def wait(self, shutdown_event: asyncio.Event) -> None:
        """Wait responsively until intake may continue or shutdown begins."""
        while not shutdown_event.is_set():
            remaining = self._until - time.monotonic()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=min(remaining, 1.0))
            except TimeoutError:
                continue
