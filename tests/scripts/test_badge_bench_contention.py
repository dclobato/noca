#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Each run records what else loaded the host and the server around it (#322)."""

from __future__ import annotations

from typing import Any

import pytest

from scripts.badge_bench.report import contention


class _Admin:
    """Stand-in admin connection that remembers the excluded database."""

    def __init__(self) -> None:
        self.excluded: str | None = None

    async def fetch(self, _sql: str, database: str) -> list[dict[str, Any]]:
        self.excluded = database
        return [{"datname": "noca", "active": 3}, {"datname": "", "active": 1}]


@pytest.mark.asyncio
async def test_contention_reports_load_and_other_backends() -> None:
    admin = _Admin()
    seen = await contention(admin, "noca_bench_s5m_a")
    assert admin.excluded == "noca_bench_s5m_a"
    assert seen["other_active_backends"] == {"noca": 3, "": 1}
    assert len(seen["loadavg"]) == 3
    assert all(value >= 0 for value in seen["loadavg"])
