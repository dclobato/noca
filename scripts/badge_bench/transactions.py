#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Physical transactions of the owned badge cycle (#323), measured without touching it.

A record is one physical database transaction, bounded by the engine itself:

* it **begins** at SQLAlchemy's ``begin`` connection event, an explicit
  ``begin()`` or the autobegin of a first statement;
* it **ends** when the dialect's ``do_commit`` or ``do_rollback`` returns, so the
  ``COMMIT`` is inside it, or when the pool invalidates its connection.

The lock and the release are therefore three records, not one: ``lock`` (the
advisory lock and its commit), ``release_drop`` (the temporary-table drops,
committed on their own) and ``release_unlock`` (the unlock and its commit). The
return of the connection to the pool is outside every transaction. The release as
a whole is reported apart, as :attr:`TransactionLog.release`, and is never summed
as a transaction.

:mod:`badge_bench.steps` names each record; this module only measures.
Each record has its step, duration, how it ended (``end``) and its ``outcome``:
``commit``, ``rollback``, ``invalidated``, or ``error:<SQLSTATE or exception>``
when a statement, the step's work or the commit itself failed. It also has the
isolation level in effect when it began, its statements and bound parameters,
the largest parameter count of one statement, the runner's RSS at its end, and,
for a committed page, the write counts it committed.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .metrics import SqlStats, read_rss_kb

COUNTERS = ("inserted", "reanchored", "revoked", "notified")


def _key(connection: Any) -> int:
    """Identify a DBAPI connection from a pool proxy or the raw connection."""
    return id(getattr(connection, "dbapi_connection", None) or connection)


def error_label(error: BaseException) -> str:
    """Return ``error:<SQLSTATE>`` for a database error, else ``error:<exception type>``."""
    sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None) or getattr(error, "sqlstate", None)
    return f"error:{sqlstate or type(error).__name__}"


@dataclass
class TransactionLog:
    """The physical transactions of one engine, in the order they ended."""

    stats: SqlStats
    records: list[dict[str, Any]] = field(default_factory=list)
    on_record: Callable[[dict[str, Any]], None] | None = None
    on_commit: Callable[[dict[str, Any]], None] | None = None  # sees a committed record before it's emitted
    release: dict[str, Any] | None = None
    committed: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNTERS, 0))
    claim_counts: dict[str, int] | None = None  # what the claimed pass had committed before this cycle
    labels: list[str | None] = field(default_factory=list)
    _open: dict[int, dict[str, Any]] = field(default_factory=dict)
    _current: dict[str, Any] | None = None
    _restore: list[Callable[[], None]] = field(default_factory=list)

    def attach(self, sync_engine: Any) -> None:
        """Listen to ``sync_engine``'s transactions; :meth:`detach` undoes it."""
        from sqlalchemy import event

        dialect = sync_engine.dialect
        commit, rollback = dialect.do_commit, dialect.do_rollback
        dialect.do_commit = self._ending(commit, "commit")
        dialect.do_rollback = self._ending(rollback, "rollback")
        self._restore.append(lambda: setattr(dialect, "do_commit", commit))
        self._restore.append(lambda: setattr(dialect, "do_rollback", rollback))
        self.stats.on_statement = self._statement
        for name, listener in (("begin", self._begin), ("handle_error", self._error), ("invalidate", self._invalid)):
            event.listen(sync_engine, name, listener)
            self._restore.append(lambda name=name, listener=listener: event.remove(sync_engine, name, listener))

    def detach(self) -> None:
        """Stop listening and restore the dialect."""
        while self._restore:
            self._restore.pop()()

    @property
    def current(self) -> dict[str, Any] | None:
        """The most recently begun transaction that is still open."""
        return self._current

    def _begin(self, conn: Any) -> None:
        options = conn.get_execution_options()
        isolation = options.get("isolation_level") or getattr(conn.dialect, "default_isolation_level", None)
        record = {
            "step": self.labels[-1] if self.labels else None,
            "isolation": str(isolation).upper() if isolation else None,
            "_started": time.perf_counter(),
            "_statements": self.stats.statements,
            "_params": self.stats.bind_params,
            "max_params": 0,
            "error": None,
            "counts": None,
        }
        self._open[_key(conn.connection)] = record
        self._current = record

    def _statement(self, params: int) -> None:
        if self._current is not None:
            self._current["max_params"] = max(self._current["max_params"], params)

    def _error(self, context: Any) -> None:
        if self._current is not None and self._current["error"] is None:
            self._current["error"] = error_label(context.original_exception)

    def _invalid(self, dbapi_connection: Any, record: Any, exception: BaseException | None) -> None:
        self._end(_key(dbapi_connection), "invalidate", "invalidated")

    def _ending(self, function: Callable[[Any], None], end: str) -> Callable[[Any], None]:
        def wrapper(connection: Any) -> None:
            try:
                function(connection)
            except BaseException as error:
                self._end(_key(connection), f"{end}_failed", error_label(error))
                raise
            self._end(_key(connection), end, "commit" if end == "commit" else "rollback")

        return wrapper

    def _end(self, key: int, end: str, outcome: str) -> None:
        record = self._open.pop(key, None)
        if record is None:
            return  # e.g. the pool's reset of a connection with no transaction open
        if self._current is record:
            self._current = None
        if outcome != "commit" and record["error"] is not None:
            outcome = record["error"]
        if outcome != "commit":
            record["counts"] = None  # rolled back: nothing it wrote stands
        else:
            if record["counts"] is not None:
                for name in COUNTERS:
                    self.committed[name] += record["counts"][name]
            if self.on_commit is not None:
                self.on_commit(record)
        started = record["_started"]
        record.update(
            step=record["step"] or "unlabeled",
            seconds=round(time.perf_counter() - started, 6),
            end=end,
            outcome=outcome,
            statements=self.stats.statements - record["_statements"],
            bind_params=self.stats.bind_params - record["_params"],
            rss_kb=read_rss_kb(),
            index=len(self.records),
        )
        for private in [name for name in record if name.startswith("_")] + ["error"]:
            del record[private]
        self.records.append(record)
        if self.on_record is not None:
            self.on_record(record)


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the transaction totals, overall and per step.

    ``seconds`` sums every transaction, rolled-back attempts included: it is the
    database work of the cycle, and the owned run's ``pass_total``. ``committed``
    and ``longest_committed`` count committed transactions only.
    """
    committed = [record for record in records if record["outcome"] == "commit"]
    steps: dict[str, dict[str, Any]] = {}
    for record in records:
        entry = steps.setdefault(
            record["step"], {"count": 0, "seconds": 0.0, "max_seconds": 0.0, "statements": 0, "max_params": 0}
        )
        entry["count"] += 1
        entry["seconds"] += record["seconds"]
        entry["max_seconds"] = max(entry["max_seconds"], record["seconds"])
        entry["statements"] += record["statements"]
        entry["max_params"] = max(entry["max_params"], record["max_params"])
    for entry in steps.values():
        entry["seconds"] = round(entry["seconds"], 6)
    return {
        "count": len(records),
        "rolled_back": len(records) - len(committed),
        "seconds": round(sum(record["seconds"] for record in records), 6),
        "committed_seconds": round(sum(record["seconds"] for record in committed), 6),
        "longest_committed": max((record["seconds"] for record in committed), default=0.0),
        "longest_committed_step": max(committed, key=lambda record: record["seconds"])["step"] if committed else None,
        "max_params": max((record["max_params"] for record in records), default=0),
        "by_step": steps,
    }
