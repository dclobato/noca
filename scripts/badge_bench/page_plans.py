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

* **prepared** -- the regime production runs in. The tree's ``stream_history`` is
  started so that its exact SQL and bound parameters can be captured, then closed
  the way the pass closes it. That text is ``PREPARE``-d once per distinct form, and
  every page runs ``EXPLAIN (ANALYZE, BUFFERS, VERBOSE, FORMAT JSON) EXECUTE`` of it with its
  own parameters, in production's order. So, as in production, a full page's
  statement is reused, and PostgreSQL may switch it to a generic plan after its
  first custom ones (``plan_cache_mode`` is left as configured).
  ``pg_prepared_statements`` before and after each execution records whether that
  plan was custom or generic.
* **literal** -- the same statement compiled with literal values; a custom-plan
  diagnostic only, never the page's verdict.

Both plans are gated here (:mod:`badge_bench.plan_gate`), where the page's full id
sets are at hand. The page's verdict is its prepared plan's. Everything is rolled
back.

Output is JSON lines, flushed per page, so a killed run keeps the pages it did:
one ``meta`` line, one ``page`` line per page, then ``done`` (or ``error``).
Timings are diagnostic: ``EXPLAIN ANALYZE`` adds overhead.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import traceback
from datetime import date, datetime
from pathlib import Path
from typing import Any, TextIO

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


async def _page(session: Any, ids: list[str]) -> Page:
    """Return the page's users, submissions, and own rows per table."""
    from sqlalchemy import func, select

    from shared.db_schema.arena import arena_submission_judgments as judgments
    from shared.db_schema.arena import arena_submissions as submissions

    own = select(submissions.c.id).where(submissions.c.user_id.in_(ids))
    submission_ids = frozenset((await session.execute(own)).scalars())
    judged = select(func.count()).select_from(judgments).where(judgments.c.submission_id.in_(own))
    rows = {"arena_submissions": len(submission_ids), "arena_submission_judgments": await session.scalar(judged)}
    return Page(frozenset(ids), submission_ids, rows)


async def _capture(session: Any, engine: Any, ids: list[str]) -> tuple[str, tuple[Any, ...]]:
    """Return the SQL and parameters the tree's ``stream_history`` sends for this page."""
    from sqlalchemy import event

    from shared.services.arena_badge_history import stream_history

    seen: list[tuple[str, tuple[Any, ...]]] = []

    def listener(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
        if not seen and statement.lstrip().upper().startswith("SELECT"):
            seen.append((statement, tuple(parameters or ())))

    event.listen(engine.sync_engine, "before_cursor_execute", listener)
    try:
        records = stream_history(session, ids, staged_members=True)
        try:
            await anext(records, None)
        finally:
            await records.aclose()  # its savepoint rollback closes the portal, as in the pass
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)
    if not seen:
        raise RuntimeError("stream_history sent no SELECT for a page")
    return seen[0]


async def _counters(driver: Any, name: str) -> tuple[int, int]:
    row = await driver.fetchrow("SELECT generic_plans, custom_plans FROM pg_prepared_statements WHERE name = $1", name)
    return (row["generic_plans"], row["custom_plans"])


async def _explain(args: argparse.Namespace, out: TextIO) -> None:
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    origin = _verify_tree(args.expect_tree)
    overrides = apply_overrides(args.override)
    from shared.services.arena_badge_history import _history_select
    from shared.services.arena_badge_population import build_pass_population
    from shared.services.arena_badge_reconcile import USER_BATCH, _user_pages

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
                },
            )
            prepared: dict[str, tuple[str, int]] = {}  # SQL text -> (name, executions)
            for index, ids in enumerate(pages):
                page = await _page(session, ids)
                sql, params = await _capture(session, engine, ids)
                name, executions = prepared.get(sql) or (f"badge_page_{len(prepared) + 1}", 0)
                if executions == 0:
                    await driver.execute(f"PREPARE {name} AS {sql}")
                before = await _counters(driver, name)
                arguments = ", ".join(sql_literal(value) for value in params)
                raw = await driver.fetchval(
                    f"{_EXPLAIN}EXECUTE {name}({arguments})" if params else _EXPLAIN + f"EXECUTE {name}"
                )
                after = await _counters(driver, name)
                prepared[sql] = (name, executions + 1)
                bound = {f"${i}": value for i, value in enumerate(params, start=1) if value is not None}
                prepared_plan = _plan(raw)
                statement = _history_select(ids, staged_members=True)
                literal_sql = str(
                    statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
                )
                literal_plan = _plan(await driver.fetchval(_EXPLAIN + literal_sql))
                _write(
                    out,
                    "page",
                    {
                        "index": index,
                        "first_user": ids[0],
                        "last_user": ids[-1],
                        "users": len(ids),
                        "page_rows": page.rows,
                        "prepared": {
                            "statement": name,
                            "execution": executions + 1,
                            "regime": regime(before, after),
                            **summary(prepared_plan, Page(page.user_ids, page.submission_ids, page.rows, bound)),
                        },
                        "literal": {"regime": "literal", **summary(literal_plan, page)},
                        "plans": {"prepared": prepared_plan, "literal": literal_plan},
                    },
                )
            for name, _ in prepared.values():
                await driver.execute(f"DEALLOCATE {name}")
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
