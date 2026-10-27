#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Name the owned cycle's transactions, and carry each page's committed counts (#323).

:class:`~badge_bench.transactions.TransactionLog` measures physical transactions;
these hooks say which step each one is. They rebind, at runtime, module globals
the cycle reaches its steps through, as the stage timer does:

* ``_try_lock`` names the lock transaction ``lock``;
* the cycle module's ``in_step`` leaves its transaction to be named by its work;
  the work factories ``_claim``, ``_page`` and ``_complete`` and the calls
  ``build_pass_population`` and ``compute_badge_awards`` name it ``claim``,
  ``page`` (``page_empty`` when no user is left), ``completion``, ``staging``
  and ``incremental``;
* the connection module's ``in_step``, which only the release calls, names the
  drops ``release_drop``;
* ``_tidy_and_return`` names the unlock ``release_unlock``, and is timed as the
  release envelope (:attr:`TransactionLog.release`), which is not a transaction.

A failure inside a step's work is recorded on its transaction before the
rollback. A page's work returns the pass it advanced; the page's committed counts
are the difference from the counts the cycle committed before it, attached to
the transaction, and the log adds them only if the transaction commits. The
claim sets that baseline: a new pass's zero counts, or a resumed pass's totals.
"""

from __future__ import annotations

import functools
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .transactions import COUNTERS, TransactionLog, error_label

CYCLE = "shared.services.arena_badge_cycle"
CONNECTION = "shared.services.arena_badge_cycle_connection"
PAGE_EMPTY = "page_empty"

_FACTORIES = (("_claim", "claim"), ("_page", "page"), ("_complete", "completion"))
_CALLS = (("build_pass_population", "staging"), ("compute_badge_awards", "incremental"))

#: Every ``(module, global)`` :func:`install` rebinds.
REBOUND: tuple[tuple[str, str], ...] = (
    (CYCLE, "in_step"),
    (CONNECTION, "in_step"),
    (CONNECTION, "_try_lock"),
    (CONNECTION, "_tidy_and_return"),
    *((CYCLE, name) for name, _ in _FACTORIES),
    *((CYCLE, name) for name, _ in _CALLS),
)


def _counts(value: Any) -> dict[str, int]:
    return {name: int(getattr(value, name, 0) or 0) for name in COUNTERS}


class _Steps:
    """The hooks of one log."""

    def __init__(self, log: TransactionLog) -> None:
        self.log = log
        self.baseline: dict[str, int] | None = None  # the counts committed before the next page

    def labelled(self, function: Callable[..., Awaitable[Any]], label: str | None) -> Callable[..., Awaitable[Any]]:
        """Name every transaction begun inside ``function`` (``None``: left to the step's work)."""

        @functools.wraps(function)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.log.labels.append(label)
            try:
                return await function(*args, **kwargs)
            finally:
                self.log.labels.pop()

        return wrapper

    def release(self, function: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        """Time the release envelope; its transactions are recorded on their own."""
        inner = self.labelled(function, "release_unlock")

        @functools.wraps(function)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            started, result = time.perf_counter(), "error"
            try:
                value = await inner(*args, **kwargs)
                result = "returned" if value else "returned_false"
                return value
            except BaseException as error:
                result = error_label(error)
                raise
            finally:
                self.log.release = {"seconds": round(time.perf_counter() - started, 6), "result": result}

        return wrapper

    def _mark(self, step: str) -> None:
        if self.log.labels:
            self.log.labels[-1] = step
        if self.log.current is not None:
            self.log.current["step"] = step

    async def _run(self, step: str, work: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        self._mark(step)
        try:
            result = await work(*args, **kwargs)
        except BaseException as error:
            if self.log.current is not None and self.log.current["error"] is None:
                self.log.current["error"] = error_label(error)
            raise
        self._account(step, result)
        return result

    def _account(self, step: str, result: Any) -> None:
        record = self.log.current
        if step == "claim":
            # A new or resumed pass: what it has already committed. ``None``: an incremental follows.
            self.baseline = _counts(result.counts) if result is not None else None
            self.log.claim_counts = self.baseline
        elif step == "page" and result is None:
            self._mark(PAGE_EMPTY)
        elif step == "page" and record is not None and self.baseline is not None:
            advanced = _counts(result[0].counts)
            record["counts"] = {name: advanced[name] - self.baseline[name] for name in COUNTERS}
            record["_advanced"] = advanced
        elif step == "incremental" and record is not None:
            record["counts"] = {**dict.fromkeys(COUNTERS, 0), "inserted": int(result)}

    def committed(self, record: dict[str, Any]) -> None:
        """Move the baseline once a page's transaction has committed."""
        advanced = record.get("_advanced")
        if advanced is not None:
            self.baseline = advanced

    def factory(self, function: Callable[..., Any], step: str) -> Callable[..., Any]:
        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            work = function(*args, **kwargs)
            return lambda session: self._run(step, work, session)

        return wrapper

    def call(self, function: Callable[..., Awaitable[Any]], step: str) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(function)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            return await self._run(step, function, *args, **kwargs)

        return wrapper


def install(log: TransactionLog) -> None:
    """Rebind the cycle's step globals so ``log`` names each transaction.

    Install after the stage timer, so these wrappers enclose its own.

    Raises:
        RuntimeError: When the tree under test has no owned cycle.
    """
    cycle, connection = sys.modules.get(CYCLE), sys.modules.get(CONNECTION)
    if cycle is None or connection is None:
        raise RuntimeError(f"the tree under test has no owned badge cycle ({CYCLE})")
    steps = _Steps(log)
    log.on_commit = steps.committed
    cycle.in_step = steps.labelled(cycle.in_step, None)  # type: ignore[attr-defined]
    connection.in_step = steps.labelled(connection.in_step, "release_drop")  # type: ignore[attr-defined]
    connection._try_lock = steps.labelled(connection._try_lock, "lock")  # type: ignore[attr-defined]
    connection._tidy_and_return = steps.release(connection._tidy_and_return)  # type: ignore[attr-defined]
    for name, step in _FACTORIES:
        setattr(cycle, name, steps.factory(getattr(cycle, name), step))
    for name, step in _CALLS:
        setattr(cycle, name, steps.call(getattr(cycle, name), step))
