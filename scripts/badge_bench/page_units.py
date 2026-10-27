#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Every history read of a page, captured completely and checked against the tree's own units (#322).

A tree with bounded reads (``shared.services.arena_badge_read_ranges``) reads a
page as a sequence of *units*, and tags each statement with an execution
option, which is never rendered into SQL: ``badge_history_unit`` (the unit's
key) on a history read, ``badge_history_metadata`` on a fetch of range starts.
:func:`capture_page` drains the tree's own ``stream_history`` for the page --
counting its records, keeping none -- and records every statement in order:

* a history read: its unit key, SQL and parameters;
* a metadata fetch: its batch number and time;
* a savepoint command (``SAVEPOINT``, ``RELEASE SAVEPOINT`` or
  ``ROLLBACK TO SAVEPOINT`` and a name, nothing else once leading comments and
  whitespace are removed): ignored, as the reads run in savepoints;
* any other statement: unclassified, which refuses the page. This fails closed:
  a read is caught however it starts (``WITH``, a comment, ...).

:func:`refusal` then compares the captured unit keys with the tree's own
enumeration (``read_units``) for the page. A page is refused unless they are
the same sequence -- a missing, duplicate, reordered or extra unit, an
unclassified statement, or a stream that raised after earlier units succeeded
each refuse it, whatever the captured plans say. Empty units are captured like
any other.

A tree without units (the C7.0 baseline and earlier) reads a page with one
untagged statement; its pages are one unit, and every statement of the drain but
a savepoint command is taken as that read, so the check still refuses any second
one.
"""

from __future__ import annotations

import importlib
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .plan_gate import Page

LEGACY = "page"

_LEADING = re.compile(r"\s+|--[^\n]*(?:\n|$)|/\*.*?\*/", re.DOTALL)
_SAVEPOINT = re.compile(
    r'(?:SAVEPOINT|RELEASE\s+SAVEPOINT|ROLLBACK\s+TO\s+SAVEPOINT)\s+(?:[A-Za-z_][A-Za-z0-9_]*|"[^"]+")\s*;?\s*',
    re.IGNORECASE,
)


def is_savepoint_command(statement: str) -> bool:
    """Return whether ``statement`` is exactly one savepoint command, after leading comments and whitespace."""
    position = 0
    while match := _LEADING.match(statement, position):
        if match.end() == position:
            break
        position = match.end()
    return _SAVEPOINT.fullmatch(statement, position) is not None


@dataclass
class Capture:
    """What draining one page's stream sent, in order."""

    history: list[tuple[Any, str, tuple[Any, ...]]] = field(default_factory=list)
    metadata: list[tuple[Any, float]] = field(default_factory=list)
    unclassified: list[str] = field(default_factory=list)
    records: int = 0
    error: str | None = None


def units_module() -> Any | None:
    """Return the tree's ``arena_badge_read_ranges``, or ``None`` for a tree without units."""
    try:
        return importlib.import_module("shared.services.arena_badge_read_ranges")
    except ModuleNotFoundError:
        return None


async def expected_units(session: Any, ids: list[str]) -> list[Any]:
    """Return the tree's own units for the page, in order; one legacy unit for a tree without them."""
    module = units_module()
    if module is None:
        return [LEGACY]
    return [unit async for unit in module.read_units(session, ids)]


def unit_key(unit: Any) -> Any:
    """Return the key the stream tags a unit's statement with (lists, as JSON round-trips it)."""
    return LEGACY if unit == LEGACY else _plain(unit.key)


def _plain(value: Any) -> Any:
    return [_plain(item) for item in value] if isinstance(value, list | tuple) else value


async def capture_page(session: Any, engine: Any, ids: list[str]) -> Capture:
    """Drain the tree's ``stream_history`` for the page and record every statement it sent."""
    from sqlalchemy import event

    from shared.services.arena_badge_history import stream_history

    legacy = units_module() is None
    capture = Capture()
    started: dict[int, float] = {}

    def before(_conn: Any, _cursor: Any, statement: str, parameters: Any, context: Any, _many: bool) -> None:
        options = getattr(context, "execution_options", None) or {}
        if "badge_history_unit" in options:
            capture.history.append((_plain(options["badge_history_unit"]), statement, tuple(parameters or ())))
        elif "badge_history_metadata" in options:
            started[id(context)] = time.perf_counter()
        elif is_savepoint_command(statement):
            pass
        elif legacy:
            capture.history.append((LEGACY, statement, tuple(parameters or ())))
        else:
            capture.unclassified.append(statement[:200])

    def after(_conn: Any, _cursor: Any, _statement: str, _parameters: Any, context: Any, _many: bool) -> None:
        options = getattr(context, "execution_options", None) or {}
        if "badge_history_metadata" in options and id(context) in started:
            elapsed = time.perf_counter() - started.pop(id(context))
            capture.metadata.append((options["badge_history_metadata"], elapsed))

    target = getattr(engine, "sync_engine", engine)  # an async engine, or a sync engine or connection
    event.listen(target, "before_cursor_execute", before)
    event.listen(target, "after_cursor_execute", after)
    try:
        async for _record in stream_history(session, ids, staged_members=True):
            capture.records += 1
    except Exception as exc:  # noqa: BLE001 -- a failed stream refuses the page, it does not end the run
        capture.error = f"{type(exc).__name__}: {str(exc)[:500]}"
    finally:
        event.remove(target, "before_cursor_execute", before)
        event.remove(target, "after_cursor_execute", after)
    return capture


def refusal(expected: list[Any], capture: Capture) -> str | None:
    """Return why the capture does not cover exactly the expected units, or ``None`` if it does."""
    if capture.error is not None:
        return f"the stream raised after {len(capture.history)} unit(s): {capture.error}"
    if capture.unclassified:
        return f"{len(capture.unclassified)} unclassified statement(s), first: {capture.unclassified[0][:120]!r}"
    want = [unit_key(unit) for unit in expected]
    got = [key for key, _sql, _params in capture.history]
    if got == want:
        return None
    counted = {repr(key): got.count(key) for key in got}
    if any(count > 1 for count in counted.values()):
        return f"duplicate unit(s) captured: {[key for key, count in counted.items() if count > 1][:3]}"
    missing = [key for key in want if key not in got]
    extra = [key for key in got if key not in want]
    if missing or extra:
        return f"captured {len(got)} of {len(want)} units; missing {missing[:3]}, unexpected {extra[:3]}"
    return f"units captured out of order: {got[:5]}"


async def unit_page(session: Any, unit: Any, ids: list[str], bound: dict[str, Any] | None = None) -> Page:
    """Return a unit's keys and own rows: its users' submissions, within its interval if heavy."""
    from sqlalchemy import func, select

    from shared.db_schema.arena import arena_submission_judgments as judgments
    from shared.db_schema.arena import arena_submissions as submissions

    users = ids if unit == LEGACY else list(unit.user_ids)
    own = select(submissions.c.id).where(submissions.c.user_id.in_(users))
    if unit != LEGACY and unit.kind == "heavy":
        if unit.lo is not None:
            own = own.where(submissions.c.created_at >= unit.lo)
        if unit.hi is not None:
            own = own.where(submissions.c.created_at < unit.hi)
    submission_ids = frozenset((await session.execute(own)).scalars())
    judged = select(func.count()).select_from(judgments).where(judgments.c.submission_id.in_(own))
    rows = {"arena_submissions": len(submission_ids), "arena_submission_judgments": await session.scalar(judged)}
    return Page(frozenset(users), submission_ids, rows, bound or {})


def literal_statement(unit: Any, ids: list[str]) -> Any:
    """Return the statement a unit reads with, for its literal diagnostic: the same users and bounds."""
    if unit == LEGACY:
        from shared.services.arena_badge_history import _history_select

        return _history_select(ids, staged_members=True)
    from shared.services.arena_badge_history_sql import unit_history_select

    return unit_history_select(unit)


def describe(unit: Any) -> dict[str, Any]:
    """Return a unit's identity for the report."""
    if unit == LEGACY:
        return {"ordinal": 0, "kind": LEGACY}
    lo, hi = (None if at is None else at.isoformat() for at in (unit.lo, unit.hi))
    users = list(unit.user_ids)
    return {"ordinal": unit.ordinal, "kind": unit.kind, "users": len(users), "first_user": users[0], "lo": lo, "hi": hi}
