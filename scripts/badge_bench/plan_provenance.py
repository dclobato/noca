#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Where a scan's key restriction comes from, proven from the plan or not at all (#322).

:mod:`badge_bench.plan_gate` accepts a scan of a page table only if its index
condition restricts the table's key to the page. This module decides that for one
condition, from ``EXPLAIN (VERBOSE, FORMAT JSON)``. It fails closed: a condition it
cannot prove is not a restriction.

A conjunct is a restriction only if it is, **entirely**, one of these shapes, once
its casts and parentheses are removed (``key`` may carry the scan's own alias):

* ``key = 'v'`` -- ``v`` of the page;
* ``key = ANY '{v,...}'`` -- every ``v`` of the page;
* ``key = $n``, ``key = ANY ARRAY[$n, ...]``, ``key = ANY $n`` -- the values bound
  to the parameters, as captured from the production call, all of the page;
* ``key = alias.column`` -- a *proven reference* (below).

A matching fragment is not enough: ``key >= 'v'`` or an array widened with ``||``
is no shape at all, so it proves nothing.

Proven references are traced through the plan's output columns:

* **page users** start at a Function Scan of ``unnest`` that ran once over a single
  argument -- a literal array or a bound parameter -- holding exactly the page's
  users, and whose only output column is the reference. Values and CTE scans do
  not show their values in a plan, so they are never page sources.
* **page submissions** are the ``id`` output of a submissions scan that passed
  the gate.

Nothing is traced through a Subquery Scan. Its output and its child's do not
correspond by position -- PostgreSQL prunes and reorders the parent's projection --
and the plan names its columns without saying which child expression each one is
(``a.source_hash AS id`` prints as ``s.id``). A reference through one is therefore
unprovable, and fails. PostgreSQL removes a subquery scan that only passes its
child through, so a page read whose columns are plain references never needs one.

Page users may restrict submissions only; page submissions may restrict judgments
only.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

_CASTS = re.compile(r"::[a-z ]+(\[\])?")
_QUALIFIER = r"(?:(?P<qualifier>\"[^\"]+\"|\w+)\.)?"
_VALUE = re.compile(r"'(?P<value>[^']*)'")
_LIST = re.compile(r"ANY '\{(?P<values>[^}']*)\}'")
_PARAMS = re.compile(r"ANY ARRAY\[(?P<params>\$\d+(?:, \$\d+)*)\]")
_ARRAY_PARAM = re.compile(r"ANY (?P<param>\$\d+)")
_PARAM = re.compile(r"(?P<param>\$\d+)")
_REFERENCE = re.compile(r"(?P<alias>\"[^\"]+\"|\w+)\.(?P<column>\w+)")
_UNNEST_LITERAL = re.compile(r"unnest\('\{(?P<values>[^}' ]*)\}'\)")
_UNNEST_PARAM = re.compile(r"unnest\((?P<param>\$\d+)\)")


def _walk(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _walk(child)


def _plain(text: str) -> str:
    """Return ``text`` without casts, parentheses or repeated spaces."""
    spaced = " ".join(re.sub(r"[()]", " ", _CASTS.sub("", text)).split())
    return spaced.replace("[ ", "[").replace(" ]", "]").replace(" ,", ",")


def _unquote(name: str) -> str:
    return name.strip('"')


def _values(text: str) -> list[str]:
    return [value.strip().strip('"') for value in text.split(",") if value.strip()]


def conjuncts(condition: str, key: str, alias: str) -> list[str]:
    """Return the right-hand sides of the conjuncts that compare ``key`` -- any operator.

    The left-hand side must be the key, bare or qualified by the scan's own alias.
    The right-hand side is everything after the first operator, so a shape test
    on it sees the operator too.
    """
    sides = []
    for conjunct in re.split(r"\bAND\b", _plain(condition)):
        term = conjunct.strip()
        match = re.fullmatch(_QUALIFIER + rf"{key}\s+(?P<rest>\S.*)", term)
        if match and match.group("qualifier") in (None, alias, f'"{alias}"'):
            sides.append(match.group("rest"))
    return sides


def _bound(param: str, params: dict[str, Any]) -> list[str] | None:
    """Return the values bound to ``param``: one value, or a captured array."""
    if param not in params or params[param] is None:
        return None
    value = params[param]
    return [str(item) for item in value] if isinstance(value, list | tuple) else [str(value)]


def restricts(rest: str, keys: frozenset[str], params: dict[str, Any], references: set[tuple[str, str]]) -> str | None:
    """Return the kind of restriction ``key <rest>`` is to ``keys``, or None if it isn't one.

    Args:
        rest: The operator and right-hand side of a key conjunct, from :func:`conjuncts`.
        keys: The page's values of that key.
        params: The bound parameters of a prepared execution (``"$1"`` -> value).
        references: The proven ``(alias, column)`` references for this key.
    """
    if not rest.startswith("= "):
        return None
    side = rest[2:]
    if match := _VALUE.fullmatch(side):
        return "literal" if match.group("value") in keys else None
    if match := _LIST.fullmatch(side):
        values = _values(match.group("values"))
        return "literal" if values and set(values) <= keys else None
    bound: list[str] | None = None
    if match := _PARAMS.fullmatch(side):
        found = [_bound(param.strip(), params) for param in match.group("params").split(",")]
        bound = None if None in found else [value for values in found if values for value in values]
    elif (match := _ARRAY_PARAM.fullmatch(side)) or (match := _PARAM.fullmatch(side)):
        bound = _bound(match.group("param"), params)
    if bound is not None:
        return "parameter" if bound and set(bound) <= keys else None
    match = _REFERENCE.fullmatch(side)
    if match and (_unquote(match.group("alias")), match.group("column")) in references:
        return "correlated"
    return None


def _source(node: dict[str, Any], users: frozenset[str], params: dict[str, Any]) -> tuple[str, str] | None:
    """Return the ``(alias, column)`` a node feeds as page users, or None if it isn't proven to."""
    if node["Node Type"] != "Function Scan" or node.get("Function Name") != "unnest":
        return None
    if node.get("Actual Loops") != 1 or round(node.get("Actual Rows", -1)) != len(users):
        return None
    call = _CASTS.sub("", node.get("Function Call") or "").replace(" ", "")
    if match := _UNNEST_LITERAL.fullmatch(call):
        values: list[str] | None = _values(match.group("values"))
    elif match := _UNNEST_PARAM.fullmatch(call):
        values = _bound(match.group("param"), params)
    else:
        return None
    if values is None or len(values) != len(users) or set(values) != users:
        return None
    outputs = node.get("Output") or []
    if len(outputs) != 1 or not (reference := _REFERENCE.fullmatch(_plain(outputs[0]))):
        return None
    alias = _unquote(node.get("Alias") or "")
    if _unquote(reference.group("alias")) != alias:
        return None
    return alias, reference.group("column")


def user_references(plan: dict[str, Any], users: frozenset[str], params: dict[str, Any]) -> set[tuple[str, str]]:
    """Return every ``(alias, column)`` of the plan proven to hold exactly the page's users."""
    return {pair for node in _walk(plan["Plan"]) if (pair := _source(node, users, params))}


def submission_references(plan: dict[str, Any], passed: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """Return every ``(alias, column)`` proven to be the ``id`` of a submissions scan that passed."""
    found = set()
    for scan in passed:
        outputs = [_plain(output) for output in scan.get("outputs") or []]
        if f"{scan['alias']}.id" in outputs:
            found.add((scan["alias"], "id"))
    return found
