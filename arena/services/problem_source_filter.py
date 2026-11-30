#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exact-match "Source" filter shared by the public catalogue and the admin problem list.

Free-text search still reaches ``source`` through full-text and trigram matching;
this filter is the other tool: pick one stored origin and list exactly its problems.

The ``source`` query value has three meanings:

* blank or absent -- no filter;
* :data:`NO_SOURCE_FILTER` -- problems whose source is ``NULL`` or blank;
* anything else -- problems whose trimmed source equals the trimmed value, compared
  case-sensitively, so ``OBI`` never matches ``OBI 2025`` or ``obi``.

The sentinel is a reserved value: ``admin_problem_service`` refuses to store it as a
problem's source, so no real origin can collide with the "No source" choice.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from shared.services.problem_package import MAX_SOURCE_CHARS

#: Query value selecting problems without a source. Reserved: never a stored source.
NO_SOURCE_FILTER = "__none__"


@dataclass(frozen=True)
class SourceOption:
    """One distinct stored source and how many visible problems carry it.

    Attributes:
        value: The trimmed source, exactly as the filter compares it.
        count: Problems in the screen's visibility scope with this source.
    """

    value: str
    count: int


@dataclass(frozen=True)
class SourceFilterOptions:
    """The selectable sources of one screen, plus the "No source" count.

    Attributes:
        options: Distinct sources in case-insensitive alphabetical order.
        no_source_count: Problems in scope whose source is ``NULL`` or blank.
    """

    options: list[SourceOption]
    no_source_count: int


@dataclass(frozen=True)
class SourceChoice:
    """One ``<option>`` of the Source select, ready for the template.

    Attributes:
        value: The submitted ``source`` value; empty for "All sources".
        label: Visible option text.
        selected: Whether this option reflects the active filter.
    """

    value: str
    label: str
    selected: bool


def normalize_source_filter(raw: str | None) -> str:
    """Return the effective ``source`` filter value, trimmed; empty means no filter.

    Args:
        raw: The raw query or form value.

    Returns:
        str: The trimmed value. It is kept even when it names no known source, so a
        stale link still filters (to an empty list) instead of silently widening.
    """
    return (raw or "").strip()


def _normalized_source() -> ColumnElement[Any]:
    """Return the stored source trimmed, with blank folded into ``NULL``."""
    return func.nullif(func.trim(ArenaProblem.source), "")


def source_filter_clause(value: str) -> ColumnElement[bool] | None:
    """Build the exact-match predicate for a normalized ``source`` value.

    Args:
        value: Output of :func:`normalize_source_filter`.

    Returns:
        The WHERE clause, or ``None`` when no filter applies. A value longer than the
        column can hold matches nothing (an empty list, not a validation error).
    """
    if not value:
        return None
    if value == NO_SOURCE_FILTER:
        return _normalized_source().is_(None)
    if len(value) > MAX_SOURCE_CHARS:
        return false()
    return func.trim(ArenaProblem.source) == value


async def list_source_options(
    session: AsyncSession,
    *,
    enabled_only: bool,
    collection_id: str | None = None,
    owner_id: str | None = None,
) -> SourceFilterOptions:
    """Return the sources selectable on one screen, with per-source counts.

    The scope is the screen's visibility only, never its other active filters, so the
    select stays stable while the user narrows the list. One grouped statement
    yields both the named sources and the "No source" count.

    Args:
        session: Active async database session.
        enabled_only: Count only enabled problems (the public catalogue). Retirement
            implies disabled, so retired problems are excluded too.
        collection_id: Restrict to one collection (the collection page).
        owner_id: Restrict to one owner (a non-admin editor's admin list).

    Returns:
        SourceFilterOptions: Sources ordered case-insensitively, as ``source_asc`` sorts.
    """
    normalized = _normalized_source().label("source_value")
    stmt = select(normalized, func.count().label("problem_count")).group_by(normalized)
    if enabled_only:
        stmt = stmt.where(ArenaProblem.enabled.is_(True))
    if collection_id is not None:
        stmt = stmt.where(ArenaProblem.collection_id == collection_id)
    if owner_id is not None:
        stmt = stmt.where(ArenaProblem.owner_id == owner_id)
    stmt = stmt.order_by(func.lower(normalized), normalized)

    options: list[SourceOption] = []
    no_source_count = 0
    for value, count in (await session.execute(stmt)).all():
        if value is None:
            no_source_count = int(count)
        else:
            options.append(SourceOption(value=value, count=int(count)))
    return SourceFilterOptions(options=options, no_source_count=no_source_count)


def source_select_choices(options: SourceFilterOptions, selected: str) -> list[SourceChoice]:
    """Build the Source select's options for the active filter value.

    "No source" is offered only when some problem in scope has no source, so the
    public lists never offer a choice that leads to an empty list. A selected value
    the screen does not offer (a stale link, or a source left only on disabled
    problems) is still shown, uncounted, so the active filter stays visible and
    clearable; it only repeats what the URL already said.

    Args:
        options: Output of :func:`list_source_options`.
        selected: The normalized active ``source`` value.

    Returns:
        list[SourceChoice]: "All sources", optional "No source", each source, then
        the unknown selected value, if any.
    """
    choices = [SourceChoice(value="", label="All sources", selected=not selected)]
    if options.no_source_count or selected == NO_SOURCE_FILTER:
        label = f"No source ({options.no_source_count})" if options.no_source_count else "No source"
        choices.append(SourceChoice(value=NO_SOURCE_FILTER, label=label, selected=selected == NO_SOURCE_FILTER))
    known = False
    for option in options.options:
        is_selected = option.value == selected
        known = known or is_selected
        choices.append(SourceChoice(value=option.value, label=f"{option.value} ({option.count})", selected=is_selected))
    if selected and selected != NO_SOURCE_FILTER and not known:
        choices.append(SourceChoice(value=selected, label=selected, selected=True))
    return choices
