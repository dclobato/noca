#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A report records the server's settings as the server shows them (#322).

Follows the suite's "try, then skip" contract: no reachable server skips.
"""

from __future__ import annotations

import os

import asyncpg
import pytest

from scripts.badge_bench.report import _PG_SETTINGS, postgres_info

pytestmark = [pytest.mark.real_db]


@pytest.mark.asyncio
async def test_settings_match_show_including_page_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """``shared_buffers`` is in 8 kB pages, which a plain ``setting || unit`` misreads."""
    monkeypatch.setenv("PGPASSWORD", os.environ.get("NOCA_DB_PASSWORD", ""))
    try:
        conn = await asyncpg.connect(
            user=os.environ.get("NOCA_DB_USER", "noca"),
            host=os.environ.get("NOCA_DB_SERVER", "localhost"),
            port=int(os.environ.get("NOCA_DB_PORT", "5432")),
            database="postgres",
        )
    except Exception as exc:  # noqa: BLE001 -- any connection failure means "no server for this test"
        pytest.skip(f"PostgreSQL is unavailable: {type(exc).__name__}")
    try:
        info = await postgres_info(conn)
        for name in _PG_SETTINGS:
            assert info["settings"][name] == await conn.fetchval(f"SHOW {name}")
    finally:
        await conn.close()
