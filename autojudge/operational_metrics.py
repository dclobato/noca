#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Low-cardinality metrics for judge infrastructure recovery."""

from prometheus_client import Counter

OPERATIONAL_FAILURES_TOTAL = Counter(
    "autojudge_operational_failures_total",
    "Judge attempts aborted because worker infrastructure failed.",
    ["job_kind", "reason"],
)

OPERATIONAL_RETRIES_TOTAL = Counter(
    "autojudge_operational_retries_total",
    "Arena jobs retained for bounded automatic recovery.",
    ["reason"],
)

OPERATIONAL_HELD_TOTAL = Counter(
    "autojudge_operational_held_total",
    "Arena jobs placed on an operator-recoverable hold.",
    ["reason"],
)
