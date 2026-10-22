#!/usr/bin/env python3
#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Benchmark the full Arena badge reconciliation on disposable synthetic databases.

Generates seeded synthetic corpora in ``noca_bench_*`` databases, runs
``compute_badge_awards(full_reconcile=True)`` of any git revision on fresh clones
in isolated, supervised processes, and compares the resulting ledgers,
streaks and notifications exactly. Never touches a database without the
benchmark marker; the admin connection must be given explicitly and without a
password (use ``PGPASSWORD`` or ``~/.pgpass``).

Usage:
    uv run python scripts/bench_badge_reconcile.py --admin-dsn postgresql://noca@localhost:5432/postgres \
        suite --scenario s100k --ref HEAD

See ``docs/BADGE_RECONCILE_BENCHMARK.md``.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.badge_bench.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
