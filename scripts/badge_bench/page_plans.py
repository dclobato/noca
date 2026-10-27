#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Child process: explain every page's history read of a full pass, on the pass's connection (#322).

Started by ``explain-pages`` like the runner: as ``python -m badge_bench.page_plans``
with the tree under test first on ``PYTHONPATH``, refusing to start if ``shared``
does not come from that tree, and connecting only through the ``NOCA_DB_*`` the
orchestrator set to a clone.

One session stages the pass with the tree's own ``build_pass_population`` and
enumerates the pages with the pass's own ``_user_pages``. For each page, in order:

* **capture** -- the tree's own ``stream_history`` is drained for the page and
  every statement it sends is recorded (:mod:`badge_bench.page_units`): each
  history read unit with its exact SQL and bound parameters, each range-metadata
  fetch, and anything else. The page is refused unless the captured units are
  exactly the tree's own ``read_units`` for it, in order.
* **prepared** -- the regime production runs in. Each distinct SQL text is
  ``PREPARE``-d once, and every unit runs ``EXPLAIN (ANALYZE, BUFFERS, VERBOSE,
  FORMAT JSON) EXECUTE`` of it with its own parameters, in production's order. So,
  as in production, a statement is reused across units and pages, and PostgreSQL
  may switch it to a generic plan after its first custom ones (``plan_cache_mode``
  is left as configured). ``pg_prepared_statements`` before and after each
  execution records whether that plan was custom or generic.
* **literal** -- the same unit statement, with the same users and bounds,
  compiled with literal values; a custom-plan diagnostic only, never the verdict.

Every unit's plans are gated here (:mod:`badge_bench.plan_gate`) against the
unit's own keys and rows. A page passes only if it was captured completely and
every unit's prepared plan passed. Everything is rolled back.

Output is JSON lines, flushed per page, so a killed run keeps the pages it did:
one ``meta`` line, one ``page`` line per page (its units, capture and plans), then
``done`` (or ``error``).
Timings are diagnostic: ``EXPLAIN ANALYZE`` adds overhead.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import time
import traceback
import warnings
from datetime import date, datetime
from pathlib import Path
from typing import Any, TextIO

from .page_units import (
    LEGACY,
    capture_page,
    describe,
    expected_units,
    literal_statement,
    refusal,
    unit_page,
    units_module,
)
from .plan_gate import Page, summary
from .runner import _database_url, _verify_tree, apply_overrides

# VERBOSE gives every node its output columns and function calls, which the gate
# traces a correlated restriction through (``plan_provenance``).
_EXPLAIN = "EXPLAIN (ANALYZE, BUFFERS, VERBOSE, FORMAT JSON) "


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="EXPLAIN every page of one full badge pass, rolled back.")
    parser.add_argument("--now", required=True, help="logical now (ISO 8601, timezone-aware)")
    parser.add_argument("--out", required=True, type=Path, help="JSON-lines output")
    parser.add_argument("--expect-tree", required=True, type=Path, help="tree that must provide `shared`")
    parser.add_argument("--override", action="append", default=[], help="module.CONSTANT=int, as for run")
    return parser.parse_args(argv)


def _write(out: TextIO, kind: str, payload: dict[str, Any]) -> None:
    out.write(json.dumps({"type": kind, **payload}, default=str) + "\n")
    out.flush()


def sql_literal(value: Any) -> str:
    """Render one bound parameter as an SQL literal for ``EXECUTE``."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, datetime | date):
        value = value.isoformat()
    if isinstance(value, list | tuple):  # an array parameter, as an array literal
        items = ('"' + str(item).replace("\\", "\\\\").replace('"', '\\"') + '"' for item in value)
        value = "{" + ",".join(items) + "}"
    return "'" + str(value).replace("'", "''") + "'"


def _plan(raw: Any) -> dict[str, Any]:
    """Return the root of an ``EXPLAIN (FORMAT JSON)`` result, decoded or not by the driver."""
    return (json.loads(raw) if isinstance(raw, str | bytes) else raw)[0]


def regime(before: tuple[int, int], after: tuple[int, int]) -> str:
    """Return which plan an execution used, from ``(generic, custom)`` counters around it."""
    generic, custom = after[0] - before[0], after[1] - before[1]
    if (generic, custom) == (1, 0):
        return "generic"
    if (generic, custom) == (0, 1):
        return "custom"
    return f"unknown (generic +{generic}, custom +{custom})"


async def _counters(driver: Any, name: str) -> tuple[int, int]:
    row = await driver.fetchrow("SELECT generic_plans, custom_plans FROM pg_prepared_statements WHERE name = $1", name)
    return (row["generic_plans"], row["custom_plans"])


class _Prepared:
    """The prepared statements of one run: one per SQL text, executed in production order."""

    def __init__(self, driver: Any) -> None:
        self.driver = driver
        self.names: dict[str, tuple[str, int]] = {}  # SQL text -> (name, executions)

    async def explain(self, sql: str, params: tuple[Any, ...]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Run ``EXPLAIN ... EXECUTE`` of ``sql`` with ``params``; return the plan and its regime facts."""
        name, executions = self.names.get(sql) or (f"badge_page_{len(self.names) + 1}", 0)
        if executions == 0:
            await self.driver.execute(f"PREPARE {name} AS {sql}")
        before = await _counters(self.driver, name)
        arguments = ", ".join(sql_literal(value) for value in params)
        raw = await self.driver.fetchval(
            f"{_EXPLAIN}EXECUTE {name}({arguments})" if params else _EXPLAIN + f"EXECUTE {name}"
        )
        after = await _counters(self.driver, name)
        self.names[sql] = (name, executions + 1)
        return _plan(raw), {"statement": name, "execution": executions + 1, "regime": regime(before, after)}

    async def close(self) -> None:
        for name, _ in self.names.values():
            await self.driver.execute(f"DEALLOCATE {name}")


def _literal_sql(unit: Any, ids: list[str]) -> str:
    from sqlalchemy.dialects import postgresql

    with warnings.catch_warnings():  # an open interval bound renders as a literal NULL, on purpose
        warnings.simplefilter("ignore")
        statement = literal_statement(unit, ids)
        return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _aggregate(units: list[dict[str, Any]], refused: str | None) -> dict[str, Any]:
    """Return a page's verdict: it passes only when completely captured and every unit's prepared plan passes."""
    reasons = [] if refused is None else [f"capture refused: {refused}"]
    for unit in units:
        reasons += [f"unit {unit['ordinal']} ({unit['kind']}): {reason}" for reason in unit["prepared"]["reasons"]]
    regimes = sorted({unit["prepared"]["regime"] for unit in units})
    return {
        "gate": "pass" if not reasons and units else "fail",
        "reasons": reasons,
        "regime": regimes[0] if len(regimes) == 1 else "mixed" if regimes else "none",
        "execution_ms": round(sum(unit["prepared"]["execution_ms"] or 0 for unit in units), 3),
        "rows": sum(unit["prepared"]["rows"] or 0 for unit in units),
        "scans": [scan | {"unit": unit["ordinal"]} for unit in units for scan in unit["prepared"]["scans"]],
        "spills": [spill for unit in units for spill in unit["prepared"]["spills"]],
    }


async def _explain_page(session: Any, engine: Any, prepared: _Prepared, index: int, ids: list[str]) -> dict[str, Any]:
    """Capture, explain and gate every history read unit of one page."""
    whole = await unit_page(session, LEGACY, ids)
    expected = await expected_units(session, ids)
    capture = await capture_page(session, engine, ids)
    refused = refusal(expected, capture)
    units: list[dict[str, Any]] = []
    plans: list[dict[str, Any]] = []
    if refused is None:
        for unit, (_key, sql, params) in zip(expected, capture.history, strict=True):
            bound = {f"${i}": value for i, value in enumerate(params, start=1) if value is not None}
            own = await unit_page(session, unit, ids, bound)
            prepared_plan, facts = await prepared.explain(sql, params)
            literal_plan = _plan(await prepared.driver.fetchval(_EXPLAIN + _literal_sql(unit, ids)))
            literal_page = Page(own.user_ids, own.submission_ids, own.rows)
            units.append(
                describe(unit)
                | {
                    "unit_rows": own.rows,
                    "prepared": facts | summary(prepared_plan, own),
                    "literal": {"regime": "literal", **summary(literal_plan, literal_page)},
                }
            )
            plans.append({"ordinal": units[-1]["ordinal"], "prepared": prepared_plan, "literal": literal_plan})
    page = _aggregate(units, refused)
    literal = [unit["literal"]["gate"] for unit in units]
    return {
        "index": index,
        "first_user": ids[0],
        "last_user": ids[-1],
        "users": len(ids),
        "page_rows": whole.rows,
        "records": capture.records,
        "capture": {
            "status": "complete" if refused is None else "refused",
            "reason": refused,
            "units_expected": len(expected),
            "units_captured": len(capture.history),
            "metadata_batches": len(capture.metadata),
            "metadata_ms": round(sum(seconds for _batch, seconds in capture.metadata) * 1000, 3),
        },
        "units": units,
        "prepared": page,
        "literal": {"regime": "literal", "gate": "pass" if literal and all(g == "pass" for g in literal) else "fail"},
        "plans": plans,
    }


async def _range_meta(session: Any) -> dict[str, Any]:
    """Return the tree's interval size, metadata batch and staged range count, if it has bounded reads."""
    module = units_module()
    if module is None:
        return {"read_range_rows": None}
    from sqlalchemy import func, select

    count = await session.scalar(select(func.count()).select_from(module.pass_read_ranges))
    return {"read_range_rows": module.READ_RANGE_ROWS, "range_batch": module.RANGE_BATCH, "read_ranges": count}


def _time_range_staging(timings: list[float]) -> None:
    """Time the tree's ``stage_read_ranges`` where staging calls it, if the tree has it."""
    sources = importlib.import_module("shared.services.arena_badge_population_sources")
    original = getattr(sources, "stage_read_ranges", None)
    if original is None:
        return

    async def timed(*args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        try:
            return await original(*args, **kwargs)
        finally:
            timings.append(time.perf_counter() - started)

    sources.stage_read_ranges = timed


async def _explain(args: argparse.Namespace, out: TextIO) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    origin = _verify_tree(args.expect_tree)
    overrides = apply_overrides(args.override)
    from shared.services.arena_badge_population import build_pass_population
    from shared.services.arena_badge_reconcile import USER_BATCH, _user_pages

    range_timings: list[float] = []
    _time_range_staging(range_timings)
    engine = create_async_engine(_database_url(), poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            connection = await session.connection()
            driver = (await connection.get_raw_connection()).driver_connection
            started = time.perf_counter()
            await build_pass_population(session, now=datetime.fromisoformat(args.now))
            staging = time.perf_counter() - started
            pages = [page async for page in _user_pages(session)]
            _write(
                out,
                "meta",
                {
                    "origin": origin,
                    "overrides": overrides,
                    "user_batch": USER_BATCH,
                    "pages": len(pages),
                    "users": [len(page) for page in pages],
                    "plan_cache_mode": await driver.fetchval("SHOW plan_cache_mode"),
                    "staging_seconds_diagnostic": round(staging, 3),
                    "range_staging_seconds_diagnostic": round(sum(range_timings), 3) if range_timings else None,
                    **await _range_meta(session),
                },
            )
            prepared = _Prepared(driver)
            for index, ids in enumerate(pages):
                _write(out, "page", await _explain_page(session, engine, prepared, index, ids))
            await prepared.close()
            await session.rollback()
    finally:
        await engine.dispose()
    _write(out, "done", {})


def main(argv: list[str] | None = None) -> int:
    """Explain every page into ``--out``; return the exit status."""
    args = _parse_args(argv)
    with args.out.open("w", encoding="utf-8") as out:
        try:
            asyncio.run(_explain(args, out))
        except BaseException as exc:  # noqa: BLE001 -- a failure is reported, not hidden
            _write(out, "error", {"error": f"{type(exc).__name__}: {str(exc)[:2000]}", "trace": traceback.format_exc()})
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
