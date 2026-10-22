#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Benchmark of the full badge reconciliation on disposable synthetic databases.

Entry point: ``scripts/bench_badge_reconcile.py``. See
``docs/BADGE_RECONCILE_BENCHMARK.md`` for the safety model, the scenarios and how
to read the results.

Modules import each other relatively: the runner child process puts the tree under
test first on ``sys.path`` and imports this package as the top-level
``badge_bench``, where the tree's own ``scripts`` package must not be needed.
"""
