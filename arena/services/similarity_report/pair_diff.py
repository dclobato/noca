#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Two-panel line comparison of the two witnesses of a similar pair.

The pair screen shows two whole sources side by side. Unlike the evolution page
of one student's attempts, neither source is the "previous" one: both are
explicit, equal witnesses, and the diff is symmetric in what it reports (lines
only on the left, lines only on the right, lines that differ in place).

The matcher, its 32 KiB source cap and its cost budget are those of
:mod:`arena.services.source_evolution_diff`. When either bound stops the
highlight the comparison reports itself unavailable and both sources stay whole,
numbered and copyable; nothing is truncated and no score changes.

The module is pure: no I/O, no ORM, no settings.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from arena.services.source_evolution_diff import common_line_runs, exceeds_diff_limit, split_source_lines

PairDiffStatus = Literal["compared", "identical", "too_large", "too_repetitive"]
RowKind = Literal["equal", "replaced", "left_only", "right_only"]


@dataclass(frozen=True, slots=True)
class PanelLine:
    """One numbered line of one source.

    Attributes:
        number: 1-based line number in that source.
        text: The line without its terminator.
    """

    number: int
    text: str


@dataclass(frozen=True, slots=True)
class DiffRow:
    """One aligned row of the two panels.

    Attributes:
        kind: ``equal`` (same on both sides), ``replaced`` (differs in place),
            ``left_only`` (right is blank) or ``right_only`` (left is blank).
        left: The left line, ``None`` for ``right_only``.
        right: The right line, ``None`` for ``left_only``.
    """

    kind: RowKind
    left: PanelLine | None
    right: PanelLine | None


@dataclass(frozen=True, slots=True)
class PairDiff:
    """The outcome of comparing the two witnesses.

    Attributes:
        status: ``compared`` when ``rows`` carry the alignment; ``identical``
            when the sources are byte-identical; ``too_large`` or
            ``too_repetitive`` when no highlight was made.
        rows: Aligned rows, empty unless ``status`` is ``compared``.
        left_lines: Every line of the left source, always complete.
        right_lines: Every line of the right source, always complete.
        left_only_lines: Lines present only on the left.
        right_only_lines: Lines present only on the right.
        replaced_lines: Rows where both sides have a differing line.
        terminators_differ: The sources agree line by line and differ only in
            their line terminators or final line break, which no highlight shows.
    """

    status: PairDiffStatus
    rows: tuple[DiffRow, ...]
    left_lines: tuple[PanelLine, ...]
    right_lines: tuple[PanelLine, ...]
    left_only_lines: int = 0
    right_only_lines: int = 0
    replaced_lines: int = 0
    terminators_differ: bool = False

    @property
    def compared(self) -> bool:
        """Whether a highlight was produced (``compared`` or ``identical``)."""
        return self.status in ("compared", "identical")


def _numbered(lines: list[str]) -> tuple[PanelLine, ...]:
    return tuple(PanelLine(number, text) for number, text in enumerate(lines, start=1))


def _gap_rows(left: tuple[PanelLine, ...], right: tuple[PanelLine, ...]) -> list[DiffRow]:
    """Align the differing lines between two shared runs.

    The first ``min`` lines of the two gaps are shown as replaced in place; the
    rest of the longer side is only on that side.
    """
    shared = min(len(left), len(right))
    rows = [DiffRow("replaced", left[index], right[index]) for index in range(shared)]
    rows.extend(DiffRow("left_only", line, None) for line in left[shared:])
    rows.extend(DiffRow("right_only", None, line) for line in right[shared:])
    return rows


def build_pair_diff(left_source: str, right_source: str) -> PairDiff:
    """Compare two explicit sources for the two-panel pair screen.

    Args:
        left_source: Stored source of the left witness.
        right_source: Stored source of the right witness.

    Returns:
        The comparison. The complete numbered lines of both sources are always
        present, whatever the status.
    """
    left_text, _ = split_source_lines(left_source)
    right_text, _ = split_source_lines(right_source)
    left_lines, right_lines = _numbered(left_text), _numbered(right_text)
    if exceeds_diff_limit(left_source) or exceeds_diff_limit(right_source):
        return PairDiff("too_large", (), left_lines, right_lines)
    if left_source == right_source:
        same = tuple(DiffRow("equal", line, line) for line in left_lines)
        return PairDiff("identical", same, left_lines, right_lines)

    runs = common_line_runs(left_text, right_text)
    if runs is None:
        return PairDiff("too_repetitive", (), left_lines, right_lines)

    rows: list[DiffRow] = []
    left_at = right_at = 0
    # The sentinel run flushes the differing lines that follow the last real match.
    for left_index, right_index, size in [*runs, (len(left_text), len(right_text), 0)]:
        rows.extend(_gap_rows(left_lines[left_at:left_index], right_lines[right_at:right_index]))
        rows.extend(DiffRow("equal", left_lines[left_index + k], right_lines[right_index + k]) for k in range(size))
        left_at, right_at = left_index + size, right_index + size
    return PairDiff(
        "compared",
        tuple(rows),
        left_lines,
        right_lines,
        left_only_lines=sum(1 for row in rows if row.kind == "left_only"),
        right_only_lines=sum(1 for row in rows if row.kind == "right_only"),
        replaced_lines=sum(1 for row in rows if row.kind == "replaced"),
        terminators_differ=left_text == right_text,
    )
