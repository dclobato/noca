#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Full-source line diff between two consecutive attempts at a problem.

The teacher's evolution page shows every attempt's **whole** source and marks
what changed since the previous evaluated attempt. This is the opposite trade
of :mod:`arena.services.output_diff`, which hides everything but a few
differing lines: nothing here is cut, folded or clipped, because the reader is
grading the code rather than being kept away from a secret answer.

A comparison is a sequence of blocks. ``current`` blocks hold the lines of the
attempt being read, numbered continuously, each flagged when it was added or
rewritten. ``removed`` blocks hold lines that existed only in the previous
attempt; they carry that attempt's numbering and sit at the point where they
used to be, so a replacement reads as "old lines, then the new ones".

Only line terminators are normalized, and only for comparing: indentation,
inner spacing and the presence of a final line break all count as differences.

Two bounds keep the work predictable, and both report themselves instead of
silently dropping a comparison:

- a source above :data:`MAX_DIFF_SOURCE_BYTES` is never compared;
- a pair whose differing region repeats the same lines so often that matching
  it costs more than :data:`MAX_MATCH_WORK` is abandoned and not compared.

The module is pure: no I/O, no ORM, no settings.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

MAX_DIFF_SOURCE_BYTES = 32768
"""Largest source, in UTF-8 bytes before any normalization, that is compared.

The cap is per source, not per pair. It bounds the diff only: larger sources are
still accepted, stored and shown in full.
"""

MAX_MATCH_WORK = 2_000_000
"""Budget of candidate line pairs the matcher may weigh for one comparison.

The byte cap alone does not bound the matcher. Each search for a longest common
run weighs, for every line of the previous attempt in range, every occurrence of
that line in the current one, and a source rewritten around a few heavily
repeated lines (a brace, a blank line) triggers one such search per repeated
line. The cost of every search is known before it runs, so the comparison is
abandoned as soon as the running total passes this budget -- roughly a quarter of
a second -- and the pair is reported as too repetitive to compare.
"""

DiffStatus = Literal["changed", "unchanged", "unchanged_line_endings", "too_large", "too_repetitive"]
FinalNewlineChange = Literal["added", "removed"]


@dataclass(frozen=True)
class SourceLine:
    """One rendered source line.

    Attributes:
        number: 1-based line number. In a ``removed`` block it counts lines of
            the previous attempt; otherwise lines of the attempt being shown.
        text: The line without its terminator.
        added: The line is new or rewritten in the attempt being shown. Always
            False in a ``removed`` block and in an attempt shown without a diff.
    """

    number: int
    text: str
    added: bool = False


@dataclass(frozen=True)
class SourceBlock:
    """A run of consecutive lines that all belong to the same version.

    Attributes:
        removed: True when the lines exist only in the previous attempt.
        lines: The lines of the run, never empty.
    """

    removed: bool
    lines: tuple[SourceLine, ...]


@dataclass(frozen=True)
class SourceDiff:
    """Outcome of comparing an attempt with the previous evaluated attempt.

    Attributes:
        status: ``changed`` when the blocks carry the differences;
            ``unchanged`` for a byte-identical resubmission;
            ``unchanged_line_endings`` when only CRLF/CR/LF terminators differ;
            ``too_large`` or ``too_repetitive`` when no comparison was made.
        blocks: The full source of the attempt being shown, interleaved with
            ``removed`` blocks when ``status`` is ``changed``.
        added_lines: Lines flagged as added or rewritten.
        removed_lines: Lines shown in ``removed`` blocks.
        final_newline: Whether the final line break appeared or disappeared, or
            None when both sources agree on it. A pair can differ in nothing
            else, which no line highlight could show.
    """

    status: DiffStatus
    blocks: tuple[SourceBlock, ...]
    added_lines: int = 0
    removed_lines: int = 0
    final_newline: FinalNewlineChange | None = None

    @property
    def compared(self) -> bool:
        """Whether a comparison was actually made."""
        return self.status not in ("too_large", "too_repetitive")


def split_source_lines(source: str) -> tuple[list[str], bool]:
    """Split a source into lines, treating CRLF, CR and LF alike.

    Only those three terminators end a line; ``str.splitlines`` would also break
    on form feeds and Unicode separators that are ordinary characters in code.

    Args:
        source: The stored source code.

    Returns:
        The lines without terminators, and whether the source ends in one.
    """
    normalized = source.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return [], False
    ends_with_newline = normalized.endswith("\n")
    lines = normalized.split("\n")
    if ends_with_newline:
        lines.pop()
    return lines, ends_with_newline


def plain_blocks(source: str) -> tuple[SourceBlock, ...]:
    """Return a source as numbered lines with nothing flagged.

    Args:
        source: The stored source code.

    Returns:
        One ``current`` block holding every line, or no block for an empty source.
    """
    lines, _ = split_source_lines(source)
    return _current_blocks(lines)


def _current_blocks(lines: list[str]) -> tuple[SourceBlock, ...]:
    if not lines:
        return ()
    return (SourceBlock(False, tuple(SourceLine(number, text) for number, text in enumerate(lines, start=1))),)


def exceeds_diff_limit(source: str) -> bool:
    """Return whether a source is too large to take part in a comparison."""
    return len(source.encode("utf-8")) > MAX_DIFF_SOURCE_BYTES


def _common_affixes(previous: list[str], current: list[str]) -> tuple[int, int]:
    """Return how many leading and trailing lines the two versions share."""
    limit = min(len(previous), len(current))
    prefix = 0
    while prefix < limit and previous[prefix] == current[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and previous[-1 - suffix] == current[-1 - suffix]:
        suffix += 1
    return prefix, suffix


def _matching_blocks(previous: list[str], current: list[str]) -> list[tuple[int, int, int]] | None:
    """Return the common runs of two line lists, or None when over budget.

    This is the recursion of ``SequenceMatcher.get_matching_blocks`` driven from
    here so that each search can be charged against :data:`MAX_MATCH_WORK`
    before it runs.

    Args:
        previous: Lines of the previous attempt's differing region.
        current: Lines of the current attempt's differing region.

    Returns:
        ``(previous_index, current_index, length)`` runs in order, or None when
        matching was abandoned.
    """
    matcher = SequenceMatcher(None, previous, current, autojunk=False)
    occurrences = Counter(current)
    # cost[i] is what searching previous[:i] weighs; a range costs a difference.
    cost = [0]
    for line in previous:
        cost.append(cost[-1] + occurrences[line])

    spent = 0
    blocks: list[tuple[int, int, int]] = []
    pending = [(0, len(previous), 0, len(current))]
    while pending:
        alo, ahi, blo, bhi = pending.pop()
        spent += cost[ahi] - cost[alo]
        if spent > MAX_MATCH_WORK:
            return None
        i, j, size = matcher.find_longest_match(alo, ahi, blo, bhi)
        if not size:
            continue
        blocks.append((i, j, size))
        if alo < i and blo < j:
            pending.append((alo, i, blo, j))
        if i + size < ahi and j + size < bhi:
            pending.append((i + size, ahi, j + size, bhi))
    blocks.sort()
    return blocks


def common_line_runs(previous: list[str], current: list[str]) -> list[tuple[int, int, int]] | None:
    """Return the runs of lines two versions share, under the same cost bound.

    This is the matching step of :func:`build_source_diff` exposed on its own,
    so a presentation that is not "the current source with the removed lines
    interleaved" (two aligned panels, for instance) reuses one matcher and one
    budget instead of keeping a copy.

    Args:
        previous: Lines of the left (or earlier) version.
        current: Lines of the right (or later) version.

    Returns:
        ``(previous_index, current_index, length)`` runs in order, covering the
        shared prefix and suffix too, or None when the pair is too repetitive
        to match within :data:`MAX_MATCH_WORK`.
    """
    prefix, suffix = _common_affixes(previous, current)
    middle = _matching_blocks(previous[prefix : len(previous) - suffix], current[prefix : len(current) - suffix])
    if middle is None:
        return None
    runs = [(prefix_i + prefix, prefix_j + prefix, size) for prefix_i, prefix_j, size in middle]
    if prefix:
        runs.insert(0, (0, 0, prefix))
    if suffix:
        runs.append((len(previous) - suffix, len(current) - suffix, suffix))
    return runs


def _final_newline_change(previous_ends: bool, current_ends: bool) -> FinalNewlineChange | None:
    if previous_ends == current_ends:
        return None
    return "added" if current_ends else "removed"


class _BlockBuilder:
    """Accumulates lines into alternating ``current`` and ``removed`` blocks."""

    def __init__(self) -> None:
        self._blocks: list[SourceBlock] = []
        self._pending: list[SourceLine] = []
        self._pending_removed = False
        self.added = 0
        self.removed = 0

    def extend(self, lines: list[str], start: int, *, removed: bool = False, added: bool = False) -> None:
        """Append consecutive lines numbered from ``start`` (0-based)."""
        if not lines:
            return
        if self._pending and self._pending_removed != removed:
            self._flush()
        self._pending_removed = removed
        self._pending.extend(SourceLine(start + offset + 1, text, added) for offset, text in enumerate(lines))
        if removed:
            self.removed += len(lines)
        elif added:
            self.added += len(lines)

    def _flush(self) -> None:
        self._blocks.append(SourceBlock(self._pending_removed, tuple(self._pending)))
        self._pending = []

    def build(self) -> tuple[SourceBlock, ...]:
        """Return the accumulated blocks."""
        if self._pending:
            self._flush()
        return tuple(self._blocks)


def build_source_diff(previous_source: str, current_source: str) -> SourceDiff:
    """Compare an attempt's source with the previous evaluated attempt's.

    Args:
        previous_source: Stored source of the attempt being compared against.
        current_source: Stored source of the attempt being shown.

    Returns:
        The current source in full, with the differences marked when a
        comparison was made.
    """
    current_lines, current_ends = split_source_lines(current_source)
    if exceeds_diff_limit(previous_source) or exceeds_diff_limit(current_source):
        return SourceDiff("too_large", _current_blocks(current_lines))
    if previous_source == current_source:
        return SourceDiff("unchanged", _current_blocks(current_lines))

    previous_lines, previous_ends = split_source_lines(previous_source)
    final_newline = _final_newline_change(previous_ends, current_ends)
    if previous_lines == current_lines:
        # Equal after normalizing terminators: the raw sources differ only in
        # which terminator they use and, possibly, in the final line break.
        status: DiffStatus = "changed" if final_newline else "unchanged_line_endings"
        return SourceDiff(status, _current_blocks(current_lines), final_newline=final_newline)

    prefix, suffix = _common_affixes(previous_lines, current_lines)
    previous_middle = previous_lines[prefix : len(previous_lines) - suffix]
    current_middle = current_lines[prefix : len(current_lines) - suffix]
    matches = _matching_blocks(previous_middle, current_middle)
    if matches is None:
        return SourceDiff("too_repetitive", _current_blocks(current_lines))

    builder = _BlockBuilder()
    builder.extend(current_lines[:prefix], 0)
    previous_at = current_at = 0
    # The sentinel run flushes whatever follows the last real match.
    for i, j, size in [*matches, (len(previous_middle), len(current_middle), 0)]:
        # A replacement reads as the old lines followed by the ones that took their place.
        builder.extend(previous_middle[previous_at:i], prefix + previous_at, removed=True)
        builder.extend(current_middle[current_at:j], prefix + current_at, added=True)
        builder.extend(current_middle[j : j + size], prefix + j)
        previous_at, current_at = i + size, j + size
    builder.extend(current_lines[len(current_lines) - suffix :], len(current_lines) - suffix)
    return SourceDiff(
        "changed",
        builder.build(),
        added_lines=builder.added,
        removed_lines=builder.removed,
        final_newline=final_newline,
    )
