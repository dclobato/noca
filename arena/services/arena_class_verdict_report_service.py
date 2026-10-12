#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-verdict submission statistics for the class-wide problem-set report.

The class report's AC column measures *problems*: one accepted submission is
enough. Teachers also asked how the attempts themselves went down, which is a
different quantity measured over *submissions*, so this module answers that
separately instead of folding it into the AC cells.

Three rules define the numbers:

  - every judged submission counts once, by the verdict of its active (most
    recent non-superseded) judgment, so repeated attempts on one problem count
    separately and a rejudged submission keeps only its current verdict;
  - a submission whose active judgment has no final verdict is pending and
    belongs to neither a count nor the denominator;
  - a frozen set reads counts frozen with it at closure, so a later purge or
    rejudgment cannot move a number the report already published. A frozen set
    whose counts were never written (they could not be rebuilt faithfully) has
    no data at all and reports none, rather than an approximation.

Everything is aggregated in the database with one ``GROUP BY`` per source, so
adding a problem set or a student adds no query. Nothing here writes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Select

from arena.models.arena_problem_sets import ArenaProblemSet
from shared.db_schema.arena import (
    arena_problem_set_verdict_count_snapshots,
    arena_submission_judgments,
    arena_submissions,
)
from shared.enumerations import Verdict
from shared.services.arena_query_helpers import set_tied_submissions_join

#: Verdicts reported as their own columns, in ``Verdict`` order. ``AC`` is
#: deliberately absent: the report already measures it per problem, and putting
#: the two side by side under one heading would read as a contradiction. ``AC``
#: submissions still count toward the denominator.
VERDICT_COLUMNS: tuple[Verdict, ...] = (
    Verdict.PE,
    Verdict.WA,
    Verdict.TLE,
    Verdict.MLE,
    Verdict.OLE,
    Verdict.RE,
    Verdict.CE,
)

#: Columns one slice occupies in the CSV: judged submissions, then a count and
#: a percentage for every verdict in ``VERDICT_COLUMNS``.
VERDICT_COLUMN_COUNT = 1 + 2 * len(VERDICT_COLUMNS)

_Position = int


@dataclass(frozen=True)
class VerdictBlock:
    """Judged-submission distribution of one report slice.

    A slice is one (student, problem set) pair, a student's total across the
    sets in the report, or the whole class. It is never built for a set that has
    no data: that case is the absence of a block, which the CSV renders as empty
    cells.

    Attributes:
        judged: Judged submissions in the slice, ``AC`` included. This is the
            denominator of every percentage.
        counts: Submissions per verdict in ``VERDICT_COLUMNS`` order.
    """

    judged: int
    counts: tuple[int, ...]

    @classmethod
    def empty(cls) -> VerdictBlock:
        """Return a block with nothing judged, for a slice without submissions.

        Returns:
            VerdictBlock: Zero judged submissions and zero counts, whose rates
            are all ``None`` because there is nothing to divide by.
        """
        return cls(judged=0, counts=(0,) * len(VERDICT_COLUMNS))

    @classmethod
    def from_counts(cls, counts: Mapping[str, int]) -> VerdictBlock:
        """Build a block from a verdict-to-count mapping, ``AC`` included.

        Args:
            counts: Verdict value to judged submissions that ended in it.

        Returns:
            VerdictBlock: The ordered block, whose denominator also covers the
            accepted submissions.
        """
        ordered = tuple(int(counts.get(verdict.value, 0)) for verdict in VERDICT_COLUMNS)
        return cls(judged=sum(ordered) + int(counts.get(Verdict.AC.value, 0)), counts=ordered)

    def merged_with(self, other: VerdictBlock) -> VerdictBlock:
        """Return the block covering both slices.

        Args:
            other: The slice to add to this one.

        Returns:
            VerdictBlock: Summed counts, so a total's percentages are computed
            over the summed submissions rather than averaged from the parts.
        """
        return VerdictBlock(
            judged=self.judged + other.judged,
            counts=tuple(mine + theirs for mine, theirs in zip(self.counts, other.counts, strict=True)),
        )

    @property
    def rates(self) -> tuple[float | None, ...]:
        """Percentage per verdict column, or ``None`` when nothing was judged.

        Returns:
            tuple: ``100 * count / judged`` per column, or one ``None`` per
            column when the slice has no judged submissions.
        """
        if self.judged <= 0:
            return (None,) * len(self.counts)
        return tuple(count / self.judged * 100 for count in self.counts)


@dataclass(frozen=True)
class VerdictAverage:
    """Class-wide values for one slice of the ``Class average`` row.

    Quantities are means over the class's active students -- including those who
    submitted nothing, the same divisor the AC average uses -- while percentages
    are aggregated over the class's submissions. The two then agree: a mean
    count divided by the mean of judged submissions reproduces the percentage
    shown, which averaging per-student percentages would not.

    Attributes:
        judged: Mean judged submissions per active student.
        counts: Mean submissions per verdict and active student.
        rates: Class-wide percentage per verdict, or ``None`` when the class
            judged nothing in this slice.
    """

    judged: float
    counts: tuple[float, ...]
    rates: tuple[float | None, ...]

    @classmethod
    def from_blocks(cls, blocks: Sequence[VerdictBlock | None], student_count: int) -> VerdictAverage | None:
        """Aggregate one column of blocks into the class-wide row.

        Args:
            blocks: The per-student blocks of one slice; ``None`` marks a set
                that carries no data at all.
            student_count: Active students in the class, the divisor of the
                means.

        Returns:
            The class-wide values, or ``None`` when no student has data for this
            slice and therefore none of the columns mean anything.
        """
        present = [block for block in blocks if block is not None]
        if not present:
            return None
        judged_total = sum(block.judged for block in present)
        verdict_totals = [sum(block.counts[position] for block in present) for position in range(len(VERDICT_COLUMNS))]
        return cls(
            judged=judged_total / student_count,
            counts=tuple(total / student_count for total in verdict_totals),
            rates=tuple(None if judged_total <= 0 else total / judged_total * 100 for total in verdict_totals),
        )


@dataclass(frozen=True)
class VerdictStudentRow:
    """One student's verdict blocks: one per problem set, plus the total.

    Attributes:
        cells: Block per problem set, in the report's column order; ``None``
            for a set that carries no data.
        total: The student's block across every set that has data, or ``None``
            when no set has data.
    """

    cells: tuple[VerdictBlock | None, ...]
    total: VerdictBlock | None


@dataclass(frozen=True)
class VerdictReport:
    """Verdict statistics for every slice of one class report.

    Attributes:
        students: Blocks keyed by student id; every queried student is present.
        set_averages: Class-wide values per problem set, ``None`` for a set
            without data.
        total_average: Class-wide values over the sets that have data, or
            ``None`` when no set has any.
    """

    students: Mapping[str, VerdictStudentRow]
    set_averages: tuple[VerdictAverage | None, ...]
    total_average: VerdictAverage | None


def _live_counts_statement(set_ids: Sequence[str]) -> Select[tuple[str, str, str, int]]:
    """Count judged submissions per (set, student, verdict) straight from the judge."""
    return (
        select(
            arena_submissions.c.problem_set_id,
            arena_submissions.c.user_id,
            arena_submission_judgments.c.final_verdict,
            func.count(),
        )
        .select_from(set_tied_submissions_join())
        .where(
            arena_submissions.c.problem_set_id.in_(set_ids),
            arena_submission_judgments.c.final_verdict.is_not(None),
        )
        .group_by(
            arena_submissions.c.problem_set_id,
            arena_submissions.c.user_id,
            arena_submission_judgments.c.final_verdict,
        )
    )


def _frozen_counts_statement(set_ids: Sequence[str]) -> Select[tuple[str, str, str, int]]:
    """Sum the counts frozen with the given sets, grouped by student and verdict."""
    return (
        select(
            arena_problem_set_verdict_count_snapshots.c.problem_set_id,
            arena_problem_set_verdict_count_snapshots.c.user_id,
            arena_problem_set_verdict_count_snapshots.c.final_verdict,
            func.sum(arena_problem_set_verdict_count_snapshots.c.submission_count),
        )
        .where(arena_problem_set_verdict_count_snapshots.c.problem_set_id.in_(set_ids))
        .group_by(
            arena_problem_set_verdict_count_snapshots.c.problem_set_id,
            arena_problem_set_verdict_count_snapshots.c.user_id,
            arena_problem_set_verdict_count_snapshots.c.final_verdict,
        )
    )


async def load_verdict_report(
    session: AsyncSession,
    *,
    problem_sets: Sequence[ArenaProblemSet],
    frozen_history_set_ids: frozenset[str] | set[str],
    student_ids: Sequence[str],
) -> VerdictReport:
    """Collect the per-verdict statistics of one class report.

    A set's counts come from its frozen snapshot when it has durable membership
    history *and* a filled counts marker, from the live submissions when it is
    closed but not frozen (or frozen without membership history, the same
    condition under which its AC column is live), and from nowhere when it has
    membership history without a marker.

    Args:
        session: Active database session; nothing is written.
        problem_sets: The closed problem sets of the class, in report order.
        frozen_history_set_ids: Sets with durable membership history, whose AC
            column comes from the result snapshot.
        student_ids: Active students of the class, the report's rows.

    Returns:
        VerdictReport: Per-student blocks, per-set class-wide values, and the
        class-wide total. A class without students or closed sets is empty
        rather than an error.
    """
    positions_by_set = {problem_set.id: position for position, problem_set in enumerate(problem_sets)}
    frozen_positions = {
        position
        for position, problem_set in enumerate(problem_sets)
        if problem_set.id in frozen_history_set_ids and problem_set.verdict_counts_frozen_at is not None
    }
    live_positions = [
        position
        for position, problem_set in enumerate(problem_sets)
        if position not in frozen_positions and problem_set.id not in frozen_history_set_ids
    ]
    data_positions = frozen_positions | set(live_positions)

    counts: dict[tuple[_Position, str], dict[str, int]] = {}
    if live_positions:
        live_set_ids = [problem_sets[position].id for position in live_positions]
        for row in await session.execute(_live_counts_statement(live_set_ids)):
            bucket = counts.setdefault((positions_by_set[row.problem_set_id], row.user_id), {})
            bucket[row.final_verdict] = int(row[3])
    if frozen_positions:
        frozen_set_ids = [problem_sets[position].id for position in frozen_positions]
        for row in await session.execute(_frozen_counts_statement(frozen_set_ids)):
            bucket = counts.setdefault((positions_by_set[row.problem_set_id], row.user_id), {})
            bucket[row.final_verdict] = bucket.get(row.final_verdict, 0) + int(row[3])

    students: dict[str, VerdictStudentRow] = {}
    for user_id in student_ids:
        cells = tuple(
            VerdictBlock.from_counts(counts.get((position, user_id), {})) if position in data_positions else None
            for position in range(len(problem_sets))
        )
        total = VerdictBlock.empty() if data_positions else None
        for cell in cells:
            if cell is not None:
                assert total is not None
                total = total.merged_with(cell)
        students[user_id] = VerdictStudentRow(cells=cells, total=total)

    rows = [students[user_id] for user_id in student_ids]
    set_averages = tuple(
        VerdictAverage.from_blocks([row.cells[position] for row in rows], len(rows))
        if position in data_positions
        else None
        for position in range(len(problem_sets))
    )
    total_average = VerdictAverage.from_blocks([row.total for row in rows], len(rows))
    return VerdictReport(students=students, set_averages=set_averages, total_average=total_average)
