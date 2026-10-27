#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Measurement of one badge pass without touching the code under test.

* :class:`StageTimer` replaces functions of the badge modules *at runtime*, in their
  defining module and in every module that imported them by name. Calls resolve
  through module globals, so internal cross-module calls (the writer's
  notifications, the effort loader, the CLEAN_CODE metrics query) are timed
  too. Stage paths nest (``a > b > c``); inclusive and exclusive times aggregate
  per path, in memory.
* :class:`SqlStats` listens to the engine's cursor events: statements, bind
  parameters, executemany rows, durations, failures, and the largest number of
  parameters bound to one statement. Statements aggregate by a fingerprint whose
  ``IN``/``VALUES`` lists are collapsed, so the table stays bounded.
* RSS comes from ``/proc/self/status`` (``VmRSS`` now, ``VmHWM`` peak).

The pass runs as one task, so a plain stack -- not a contextvar -- tracks the
current stage; SQL events read the same stack from inside SQLAlchemy's greenlet.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

_PLACEHOLDER = re.compile(r"\$\d+(::[A-Z ]+(\(\d+\))?(\[\])?)?")
_LIST = re.compile(r"\?(\s*,\s*\?)+")
_ROWS = re.compile(r"\(\?\.\.\.\)(\s*,\s*\(\?\.\.\.\))+")
_WRAPPED_ATTR = "__badge_bench_original__"


def read_rss_kb(field_name: str = "VmRSS", status_path: Path = Path("/proc/self/status")) -> int:
    """Return a memory field of ``/proc/<pid>/status`` in KiB (0 when unavailable)."""
    try:
        for line in status_path.read_text(encoding="ascii").splitlines():
            if line.startswith(f"{field_name}:"):
                return int(line.split()[1])
    except OSError:
        return 0
    return 0


def fingerprint(statement: str) -> str:
    """Return a short, bounded identity for ``statement`` with literal lists collapsed."""
    normalized = _PLACEHOLDER.sub("?", " ".join(statement.split()))
    normalized = _ROWS.sub("(?...)", _LIST.sub("?...", normalized))
    return hashlib.sha1(normalized.encode()).hexdigest()[:12]


def _jsonable(value: Any) -> Any:
    """Make a bound parameter JSON-safe for SQL capture."""
    if isinstance(value, datetime | date):
        return {"__datetime__" if isinstance(value, datetime) else "__date__": value.isoformat()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return value


class StageTimer:
    """Nested wall-clock timing of wrapped functions, aggregated per stage path."""

    def __init__(self) -> None:
        """Start with an empty stack and no stages."""
        self.stack: list[list[Any]] = []  # [name, start, child_seconds]
        self.stages: dict[str, dict[str, Any]] = {}
        # Only these results are kept, as running totals of their counter fields:
        # holding every stage's return value would keep the event lists alive and
        # inflate the very RSS being measured, and a batched pass calls the writer
        # once per batch.
        self.keep_results: dict[str, tuple[str, ...]] = {"apply_badge_awards": ("inserted", "reanchored", "revoked")}
        self.results: dict[str, dict[str, int]] = {}
        self.on_top_level: Callable[[str, dict[str, Any]], None] | None = None

    @property
    def path(self) -> str:
        """Return the current stage path (empty outside any stage)."""
        return " > ".join(frame[0] for frame in self.stack)

    def _enter(self, name: str) -> None:
        self.stack.append([name, time.perf_counter(), 0.0])

    def _exit(self, error: BaseException | None) -> None:
        path = self.path
        name, started, children = self.stack.pop()
        elapsed = time.perf_counter() - started
        if self.stack:
            self.stack[-1][2] += elapsed
        entry = self.stages.setdefault(path, {"calls": 0, "seconds": 0.0, "self_seconds": 0.0, "errors": 0})
        entry["calls"] += 1
        entry["seconds"] += elapsed
        entry["self_seconds"] += elapsed - children
        entry["errors"] += error is not None
        if len(self.stack) <= 2 and self.on_top_level is not None:
            self.on_top_level(path, {"name": name, "seconds": elapsed, "error": repr(error) if error else None})

    def _keep(self, name: str, result: Any) -> None:
        """Add ``result``'s counter fields to the running totals of ``name``."""
        fields = self.keep_results.get(name)
        if fields is None:
            return
        totals = self.results.setdefault(name, dict.fromkeys(fields, 0))
        for counter in fields:
            totals[counter] += int(getattr(result, counter, 0) or 0)

    def wrap(self, name: str, function: Callable[..., Any]) -> Callable[..., Any]:
        """Return a timing wrapper around a sync or async ``function``."""
        if inspect.iscoroutinefunction(function):

            @functools.wraps(function)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                self._enter(name)
                try:
                    result = await function(*args, **kwargs)
                except BaseException as exc:
                    self._exit(exc)
                    raise
                self._exit(None)
                self._keep(name, result)
                return result

            setattr(async_wrapper, _WRAPPED_ATTR, function)
            return async_wrapper

        @functools.wraps(function)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            self._enter(name)
            try:
                result = function(*args, **kwargs)
            except BaseException as exc:
                self._exit(exc)
                raise
            self._exit(None)
            return result

        setattr(sync_wrapper, _WRAPPED_ATTR, function)
        return sync_wrapper


PER_ROW_HELPERS = frozenset({"as_utc", "timezone_name", "timezone_name_for_country", "consecutive_runs"})

# Stages timed even by ``minimal``: they mark a phase boundary of the full pass
# (#322). ``build_pass_population`` stages the population inputs and runs every
# population statement; the pages come after it returns, so its time is the
# staging phase and the rest of ``reconcile_full_pass`` is the page phase. A tree
# without the function (the #321 reference ``4d31f19a``) is simply not marked.
PHASE_MARKERS: tuple[tuple[str, str], ...] = (
    ("shared.services.arena_badge_population", "build_pass_population"),
    ("shared.services.arena_badge_read_ranges", "stage_read_ranges"),
)


def _is_stage(name: str, function: Callable[..., Any]) -> bool:
    """Return whether ``function`` is a pass stage rather than a per-row helper."""
    if inspect.iscoroutinefunction(function):
        return True
    return not name.startswith("_") and name not in PER_ROW_HELPERS


def select_targets(
    module_prefixes: tuple[str, ...], root_module: str, *, minimal: bool
) -> dict[int, tuple[str, Callable[..., Any]]]:
    """Choose which functions to time, keyed by ``id(function)``.

    ``minimal`` times only the stages the root module calls directly: its coroutine
    functions and its public sync rule functions (``per_ac_awards``, ...), plus the
    :data:`PHASE_MARKERS` the tree under test has.
    Otherwise every coroutine function of the badge modules is added, plus their
    ``*_awards`` / ``reconcile_*`` rule functions. Private sync functions and the
    per-row helpers in :data:`PER_ROW_HELPERS` are never wrapped: they run once per
    submission, and timing them would dominate what is being measured.
    """
    targets: dict[int, tuple[str, Callable[..., Any]]] = {}
    root = sys.modules[root_module]
    for name, value in vars(root).items():
        if inspect.isfunction(value) and value.__module__.startswith(module_prefixes) and _is_stage(name, value):
            targets[id(value)] = (name, value)
    for module_name, name in PHASE_MARKERS:
        marker = getattr(sys.modules.get(module_name), name, None)
        if inspect.isfunction(marker):
            targets.setdefault(id(marker), (name, marker))
    if minimal:
        return targets
    for module_name, module in list(sys.modules.items()):
        if not module_name.startswith(module_prefixes):
            continue
        for name, value in vars(module).items():
            if not inspect.isfunction(value) or value.__module__ != module_name:
                continue
            if inspect.iscoroutinefunction(value) or name.endswith("_awards") or name.startswith("reconcile_"):
                targets.setdefault(id(value), (name, value))
    return targets


def install(timer: StageTimer, targets: dict[int, tuple[str, Callable[..., Any]]], prefix: str = "shared.") -> int:
    """Rebind every global that names a target function to its wrapper; return rebinds."""
    wrappers = {key: timer.wrap(name, function) for key, (name, function) in targets.items()}
    rebinds = 0
    for module_name, module in list(sys.modules.items()):
        if not module_name.startswith(prefix):
            continue
        namespace = vars(module)
        for attr, value in list(namespace.items()):
            wrapper = wrappers.get(id(value))
            if wrapper is not None and targets[id(value)][1] is value:
                namespace[attr] = wrapper
                rebinds += 1
    return rebinds


def uninstall(prefix: str = "shared.") -> int:
    """Restore every wrapped global to its original function; return restores.

    The runner never needs it (the process ends); tests do, to leave modules clean.
    """
    restored = 0
    for module_name, module in list(sys.modules.items()):
        if not module_name.startswith(prefix):
            continue
        namespace = vars(module)
        for attr, value in list(namespace.items()):
            original = getattr(value, _WRAPPED_ATTR, None)
            if original is not None and callable(value):
                namespace[attr] = original
                restored += 1
    return restored


@dataclass
class SqlStats:
    """Cursor-level statement accounting, aggregated per fingerprint."""

    timer: StageTimer | None = None
    capture: bool = False
    statements: int = 0
    bind_params: int = 0
    executemany_rows: int = 0
    max_params: int = 0
    max_params_at: dict[str, Any] = field(default_factory=dict)
    failures: list[dict[str, Any]] = field(default_factory=list)
    by_fingerprint: dict[str, dict[str, Any]] = field(default_factory=dict)
    on_failure: Callable[[dict[str, Any]], None] | None = None
    on_statement: Callable[[int], None] | None = None  # the largest parameter count of each statement
    first_statement_at: float | None = None

    def attach(self, sync_engine: Any) -> None:
        """Register the listeners on a SQLAlchemy (sync) engine."""
        from sqlalchemy import event

        event.listen(sync_engine, "before_cursor_execute", self._before)
        event.listen(sync_engine, "after_cursor_execute", self._after)
        event.listen(sync_engine, "handle_error", self._error)

    def detach(self, sync_engine: Any) -> None:
        """Remove the listeners registered by :meth:`attach`."""
        from sqlalchemy import event

        event.remove(sync_engine, "before_cursor_execute", self._before)
        event.remove(sync_engine, "after_cursor_execute", self._after)
        event.remove(sync_engine, "handle_error", self._error)

    def _shape(self, parameters: Any, executemany: bool) -> tuple[int, int, int]:
        """Return ``(rows, total params, params of the largest single execution)``."""
        if executemany:
            rows = list(parameters or [])
            sizes = [len(row) for row in rows]
            return len(rows), sum(sizes), max(sizes, default=0)
        size = len(parameters or ())
        return 1, size, size

    def _before(self, conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
        rows, total, largest = self._shape(parameters, executemany)
        if self.first_statement_at is None:
            self.first_statement_at = time.perf_counter()
        context._bench = (time.perf_counter(), statement, parameters, rows, total, largest)

    def _record(self, context: Any, error: BaseException | None) -> None:
        started, statement, parameters, rows, total, largest = context._bench
        elapsed = time.perf_counter() - started
        stage = self.timer.path if self.timer else ""
        key = fingerprint(statement)
        self.statements += 1
        self.bind_params += total
        self.executemany_rows += rows if rows > 1 else 0
        entry = self.by_fingerprint.setdefault(
            key,
            {"count": 0, "seconds": 0.0, "max_seconds": 0.0, "max_params": 0, "stage": stage, "sql": statement[:400]},
        )
        entry["count"] += 1
        entry["seconds"] += elapsed
        entry["max_params"] = max(entry["max_params"], largest)
        if elapsed >= entry["max_seconds"]:
            entry["max_seconds"] = elapsed
            if self.capture:
                entry["capture"] = {"sql": statement, "params": _jsonable(list(parameters or ()))}
        if self.on_statement is not None:
            self.on_statement(largest)
        if largest > self.max_params:
            self.max_params = largest
            self.max_params_at = {"fingerprint": key, "stage": stage}
        if error is not None:
            failure = {
                "fingerprint": key,
                "stage": stage,
                "params": largest,
                "seconds": elapsed,
                "error": f"{type(error).__name__}: {str(error)[:500]}",
            }
            self.failures.append(failure)
            if self.on_failure is not None:
                self.on_failure(failure)

    def _after(self, conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
        self._record(context, None)

    def _error(self, exception_context: Any) -> None:
        context = exception_context.execution_context
        if context is not None and hasattr(context, "_bench"):
            self._record(context, exception_context.original_exception)

    def summary(self, top: int = 25) -> dict[str, Any]:
        """Return totals and the ``top`` fingerprints by total time (captures stripped)."""
        ranked = sorted(self.by_fingerprint.items(), key=lambda item: item[1]["seconds"], reverse=True)
        return {
            "statements": self.statements,
            "bind_params": self.bind_params,
            "executemany_rows": self.executemany_rows,
            "max_params_one_statement": self.max_params,
            "max_params_at": self.max_params_at,
            "fingerprints": len(self.by_fingerprint),
            "failures": self.failures,
            "top": [
                {"fingerprint": key, **{k: v for k, v in entry.items() if k != "capture"}}
                for key, entry in ranked[:top]
            ],
        }

    def captures(self, top: int = 10) -> list[dict[str, Any]]:
        """Return the captured slowest execution of the ``top`` fingerprints by total time."""
        ranked = sorted(self.by_fingerprint.items(), key=lambda item: item[1]["seconds"], reverse=True)
        return [{"fingerprint": key, "stage": e["stage"], **e["capture"]} for key, e in ranked[:top] if "capture" in e]
