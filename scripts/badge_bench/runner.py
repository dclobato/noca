#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Child process: run one full badge reconciliation and report what it cost.

Started by the orchestrator as ``python -m badge_bench.runner`` with the tree under
test first on ``PYTHONPATH`` and its working directory set to that tree, so
``shared`` resolves there; the runner refuses to start if it does not. The
connection comes only from the ``NOCA_DB_*`` variables the orchestrator set to the
cloned benchmark database. Nothing else of the application is imported -- no
configuration module, Valkey or mailer.

The pass is exactly what the rating loop runs: ``compute_badge_awards(session,
full_reconcile=True, now=...)`` followed by ``session.commit()``. Metrics stream to
a JSON-lines side file: one line per finished top-level stage and per failed
statement, flushed immediately, then a final ``result`` (or ``error``) line, so an
interrupted pass still leaves evidence behind.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from .metrics import SqlStats, StageTimer, install, read_rss_kb, select_targets

_PREFIXES = ("shared.services.arena_badge", "shared.services.arena_notification_service")
_ROOT = "shared.services.arena_badges"


class SideFile:
    """Append-only JSON-lines writer that flushes every line."""

    def __init__(self, handle: TextIO) -> None:
        """Wrap an open text handle."""
        self.handle = handle
        self.started = time.perf_counter()

    def write(self, kind: str, payload: dict[str, Any]) -> None:
        """Write one line with its type, elapsed time and current RSS."""
        line = {"type": kind, "t": round(time.perf_counter() - self.started, 4), "rss_kb": read_rss_kb(), **payload}
        self.handle.write(json.dumps(line, default=str) + "\n")
        self.handle.flush()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run one instrumented full badge reconciliation.")
    parser.add_argument("--now", required=True, help="logical now (ISO 8601, timezone-aware)")
    parser.add_argument("--side-file", required=True, type=Path)
    parser.add_argument("--expect-tree", required=True, type=Path, help="tree that must provide `shared`")
    parser.add_argument("--instrument", choices=("full", "minimal"), default="full")
    parser.add_argument("--capture-sql", type=Path, default=None, help="write the slowest statements here")
    parser.add_argument(
        "--override",
        action="append",
        default=[],
        help="module.CONSTANT=int, set before the pass (badge modules only)",
    )
    return parser.parse_args(argv)


def apply_overrides(overrides: list[str]) -> dict[str, int]:
    """Set integer module constants of the badge services before the pass.

    Only ``shared.services.arena_badge*`` modules and existing integer
    constants (UPPER_CASE or ``_UPPER_CASE``) are accepted, so an override can
    vary a batch or chunk size but never inject code or invent a setting.

    Args:
        overrides: ``module.CONSTANT=value`` items, the module relative to
            ``shared.services``.

    Returns:
        Each applied ``module.CONSTANT`` mapped to its new value.

    Raises:
        ValueError: On a malformed item, a module outside the badge services,
            or a name that is not an existing integer constant.
    """
    import importlib

    applied: dict[str, int] = {}
    for item in overrides:
        target, _, raw = item.partition("=")
        module_name, _, constant = target.rpartition(".")
        if not module_name.startswith("arena_badge") or not re.fullmatch(r"_?[A-Z][A-Z0-9_]*", constant):
            raise ValueError(f"override {item!r}: expected arena_badge_<module>.CONSTANT=<int>")
        module = importlib.import_module(f"shared.services.{module_name}")
        current = getattr(module, constant, None)
        if type(current) is not int:
            raise ValueError(f"override {item!r}: {module_name}.{constant} is not an integer constant")
        value = int(raw)
        if value < 1:
            raise ValueError(f"override {item!r}: the value must be a positive integer")
        setattr(module, constant, value)
        applied[target] = value
    return applied


def _database_url() -> Any:
    """Build the URL of the benchmark clone from the ``NOCA_DB_*`` the orchestrator set."""
    from sqlalchemy.engine import URL

    return URL.create(
        "postgresql+asyncpg",
        username=os.environ["NOCA_DB_USER"],
        password=os.environ.get("NOCA_DB_PASSWORD") or None,
        host=os.environ["NOCA_DB_SERVER"],
        port=int(os.environ["NOCA_DB_PORT"]),
        database=os.environ["NOCA_DB_NAME"],
    )


def _verify_tree(expected: Path) -> str:
    """Return where ``shared`` was imported from, refusing any other tree."""
    import shared.services.arena_badges as badges

    origin = Path(badges.__file__).resolve()
    if not origin.is_relative_to(expected.resolve()):
        raise RuntimeError(f"imported {origin}, not from the tree under test {expected}")
    return str(origin)


async def _run(args: argparse.Namespace, side: SideFile) -> dict[str, Any]:
    rss_start = read_rss_kb()
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    origin = _verify_tree(args.expect_tree)
    overrides = apply_overrides(args.override)
    badges = sys.modules[_ROOT]
    rss_imported = read_rss_kb()

    timer = StageTimer()
    timer.on_top_level = lambda path, info: side.write("stage", {"path": path, **info})
    targets = select_targets(_PREFIXES, _ROOT, minimal=args.instrument == "minimal")
    rebinds = install(timer, targets)
    stats = SqlStats(timer=timer, capture=args.capture_sql is not None)
    stats.on_failure = lambda failure: side.write("sql_error", failure)
    engine = create_async_engine(_database_url(), pool_pre_ping=True)
    side.write(
        "meta",
        {
            "origin": origin,
            "wrapped": len(targets),
            "rebinds": rebinds,
            "instrument": args.instrument,
            "overrides": overrides,
        },
    )

    try:
        connect_started = time.perf_counter()
        async with engine.connect() as warmup:
            server = await warmup.scalar(text("SELECT current_database()"))
        connect_seconds = time.perf_counter() - connect_started
        if server != os.environ["NOCA_DB_NAME"]:
            raise RuntimeError(f"connected to {server!r}, expected {os.environ['NOCA_DB_NAME']!r}")
        # Listen only after the warm-up, so dialect initialization is not counted.
        stats.attach(engine.sync_engine)
        rss_before = read_rss_kb()
        now = datetime.fromisoformat(args.now)
        pass_started = time.perf_counter()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            inserted = await badges.compute_badge_awards(session, full_reconcile=True, now=now)
            commit_started = time.perf_counter()
            await session.commit()
            committed = time.perf_counter()
    finally:
        await engine.dispose()
    if args.capture_sql is not None:
        args.capture_sql.write_text(json.dumps(stats.captures(), default=str), encoding="utf-8")
    counts = timer.results.get("apply_badge_awards", {})
    first_statement = stats.first_statement_at or pass_started
    return {
        "overrides": overrides,
        "inserted": inserted,
        "write_counts": {name: counts.get(name) for name in ("inserted", "reanchored", "revoked")},
        "seconds": {
            "connect": round(connect_seconds, 4),
            "pass_total": round(committed - pass_started, 4),
            "compute": round(commit_started - pass_started, 4),
            "commit": round(committed - commit_started, 4),
            "transaction": round(committed - first_statement, 4),
        },
        "rss_kb": {
            "start": rss_start,
            "after_import": rss_imported,
            "before_pass": rss_before,
            "end": read_rss_kb(),
            "peak": read_rss_kb("VmHWM"),
        },
        "stages": {
            path: {k: round(v, 4) if isinstance(v, float) else v for k, v in e.items()}
            for path, e in timer.stages.items()
        },
        "sql": stats.summary(),
    }


def main(argv: list[str] | None = None) -> int:
    """Run the pass, streaming metrics to the side file; return the exit status."""
    args = _parse_args(argv)
    with args.side_file.open("a", encoding="utf-8") as handle:
        side = SideFile(handle)
        try:
            result = asyncio.run(_run(args, side))
        except BaseException as exc:  # noqa: BLE001 -- every failure is a measured outcome
            side.write(
                "error", {"error": f"{type(exc).__name__}: {str(exc)[:2000]}", "trace": traceback.format_exc()[-4000:]}
            )
            return 2
        side.write("result", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
