#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Traffic counters and phase timings of one interactive test-case attempt.

The counters are kept by the bridge itself, beside the transcript recorder, so
they stay exact after the transcript hits its capture cap. A line is a
newline-terminated chunk of protocol text plus a trailing unterminated one at
EOF; it is not a query, because the bridge does not know the protocol.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

from autojudge.interactive_transcript import TranscriptDirection


@dataclass(frozen=True)
class InteractiveTraffic:
    """Relayed lines and bytes per direction, excluding the validator's case input."""

    user_lines: int = 0
    validator_lines: int = 0
    user_bytes: int = 0
    validator_bytes: int = 0


@dataclass
class TrafficCounter:
    """Count relayed lines and bytes per direction, independently of the transcript."""

    _bytes: dict[str, int] = field(default_factory=lambda: {"user": 0, "validator": 0})
    _lines: dict[str, int] = field(default_factory=lambda: {"user": 0, "validator": 0})
    _open_line: dict[str, bool] = field(default_factory=lambda: {"user": False, "validator": False})

    def record(self, direction: TranscriptDirection, chunk: bytes) -> None:
        """Count one relayed chunk."""
        if not chunk:
            return
        self._bytes[direction] += len(chunk)
        self._lines[direction] += chunk.count(b"\n")
        self._open_line[direction] = not chunk.endswith(b"\n")

    def close(self, direction: TranscriptDirection) -> None:
        """Count a trailing line that ended at EOF without a newline."""
        if self._open_line[direction]:
            self._lines[direction] += 1
            self._open_line[direction] = False

    def build(self) -> InteractiveTraffic:
        """Return the counts, including any line still open."""
        for direction in ("user", "validator"):
            self.close(direction)
        return InteractiveTraffic(
            user_lines=self._lines["user"],
            validator_lines=self._lines["validator"],
            user_bytes=self._bytes["user"],
            validator_bytes=self._bytes["validator"],
        )


@dataclass(frozen=True)
class InteractivePhaseTimings:
    """Worker-observed duration of each phase of one case run, in milliseconds.

    Attributes:
        setup_ms: Run-artifact reset, isolate init, and starting both processes.
        conversation_ms: The bridge relaying until both processes ended.
        finalize_ms: Reading and parsing both isolate meta files.
    """

    setup_ms: int
    conversation_ms: int
    finalize_ms: int


def elapsed_ms(started: float) -> int:
    """Return whole milliseconds since a ``time.monotonic()`` reading."""
    return max(0, round((time.monotonic() - started) * 1000))


@dataclass(frozen=True)
class CaseAttemptTiming:
    """Where one case attempt sits in its dispatch, and how long it took.

    Attributes:
        dispatch_id: The ``judge_dispatches`` row of this attempt's dispatch.
        started_at: Wall-clock start, before acquiring the container pair.
        finished_at: Wall-clock end, after the bridge result was finalized.
        duration_ms: Monotonic duration between the two readings.
        acquire_ms: Container pair acquisition and artifact copy; zero when the
            pair was reused from the previous case.
    """

    dispatch_id: str
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    acquire_ms: int
