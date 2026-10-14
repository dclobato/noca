#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The evidence behind one similarity score: the pair and its two witnesses.

A pair is opened from stored data alone. The URL names a problem and two users;
the witnesses are whatever the stored pair row points at, so a submission id the
client supplies never grants anything. The same resolver backs the pair screen
and the check made when a detail page, source download or feedback form is
reached from it, and it applies every rule at each destination:

- the report is available and the problem belongs to the frozen composition;
- both participants are in the roster read for this request;
- each witness belongs to the set, the pair's problem and the participant it is
  stored for, and both are in the same supported language.

Any failure is one error; nothing is shown partially.

Functions take an explicit ``AsyncSession``, never write and never commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.similarity_report.models import ReportScope, ReportState
from arena.services.similarity_report.pair_diff import PairDiff, build_pair_diff
from arena.services.similarity_report.reading import build_report
from shared.db_schema import languages as languages_table
from shared.db_schema.arena import arena_similarity_pairs, arena_submissions, arena_users
from shared.services.arena_query_helpers import single_active_arena_judgment_subquery
from shared.services.similarity_reading import (
    SUPPORTED_LANGUAGE_IDS,
    RequestedParameters,
    ScaleState,
    canonical_pair,
    scale_intensity,
)

EarlierSide = Literal["left", "right", "simultaneous"]


EVIDENCE_GONE = (
    "This evidence is no longer available: the list may have been reopened, or a student may have left the class."
)
"""Refusal text of every similarity evidence route, shown by the error page."""


class SimilarityPairNotFoundError(LookupError):
    """The pair or its evidence is not available to read."""


@dataclass(frozen=True, slots=True)
class Witness:
    """One of the two submissions that produced a pair's score.

    Attributes:
        submission_id: The submission.
        user_id: Its author.
        user_name: Author's display name.
        language_id: Registry key of the language.
        language_name: Display name of the language.
        submitted_at: Registration time (``created_at``).
        judgment_status: Status of the active judgment, ``None`` if unjudged.
        verdict: Final verdict of the active judgment, ``None`` while it has
            none; an unjudged or pending submission is still a witness.
        source_code: The stored source, complete and unmodified.
    """

    submission_id: str
    user_id: str
    user_name: str
    language_id: str
    language_name: str
    submitted_at: datetime
    judgment_status: str | None
    verdict: str | None
    source_code: str


@dataclass(frozen=True, slots=True)
class StoredPair:
    """A stored pair with its two validated witnesses.

    Attributes:
        problem_id: The problem the pair was compared on.
        score: Raw stored similarity.
        left: Witness of ``user_low_id``.
        right: Witness of ``user_high_id``.
    """

    problem_id: str
    score: float
    left: Witness
    right: Witness


@dataclass(frozen=True, slots=True)
class PairEvidence:
    """Everything the pair screen presents.

    Attributes:
        pair: The stored pair and its witnesses.
        arena_number: Public number of the problem.
        problem_title: Title of the problem.
        median_score: Current median of the problem over the roster, ``None``
            without compared pairs.
        intensity: Position of the score on the problem's color scale.
        scale_state: What the color scale can show.
        earlier: Which witness was registered first by ``created_at``;
            ``simultaneous`` for equal timestamps. Never inferred from ids, and
            never a statement about who copied.
        diff: The two-panel comparison.
    """

    pair: StoredPair
    arena_number: int
    problem_title: str
    median_score: float | None
    intensity: float
    scale_state: ScaleState
    earlier: EarlierSide
    diff: PairDiff


async def _load_witnesses(session: AsyncSession, submission_ids: tuple[str, str]) -> dict[str, dict[str, object]]:
    active = single_active_arena_judgment_subquery(
        select(arena_submissions.c.id).where(arena_submissions.c.id.in_(submission_ids))
    )
    rows = await session.execute(
        select(
            arena_submissions.c.id,
            arena_submissions.c.user_id,
            arena_submissions.c.problem_set_id,
            arena_submissions.c.problem_id,
            arena_submissions.c.language_id,
            arena_submissions.c.created_at,
            arena_submissions.c.source_code,
            arena_users.c.nome,
            languages_table.c.name,
            active.c.status,
            active.c.final_verdict,
        )
        .select_from(
            arena_submissions.join(arena_users, arena_submissions.c.user_id == arena_users.c.id)
            .join(languages_table, arena_submissions.c.language_id == languages_table.c.id)
            .outerjoin(active, active.c.submission_id == arena_submissions.c.id)
        )
        .where(arena_submissions.c.id.in_(submission_ids))
    )
    return {row.id: dict(row._mapping) for row in rows}


def _witness(row: dict[str, object]) -> Witness:
    return Witness(
        submission_id=str(row["id"]),
        user_id=str(row["user_id"]),
        user_name=str(row["nome"]),
        language_id=str(row["language_id"]),
        language_name=str(row["name"]),
        submitted_at=row["created_at"],  # type: ignore[arg-type]
        judgment_status=row["status"],  # type: ignore[arg-type]
        verdict=row["final_verdict"],  # type: ignore[arg-type]
        source_code=str(row["source_code"]),
    )


async def resolve_stored_pair(
    session: AsyncSession,
    scope: ReportScope,
    *,
    roster: dict[str, str],
    problem_id: str,
    user_a: str,
    user_b: str,
) -> StoredPair:
    """Resolve a stored pair and validate both witnesses.

    Args:
        session: Active database session (read-only).
        scope: The authorized scope for the set named in the URL.
        roster: The active roster read for this request.
        problem_id: The live problem id from the URL.
        user_a: One participant, in any order.
        user_b: The other participant.

    Returns:
        The pair with its witnesses; ``left`` belongs to the lexically lower id.

    Raises:
        SimilarityPairNotFoundError: If the report is not available, the problem
            is not in the frozen composition, either participant left the roster,
            no pair is stored, or a witness fails any association check.
    """
    low, high = canonical_pair(user_a, user_b)
    available = {row.problem_id for row in scope.composition if row.problem_id is not None}
    if (
        scope.state is not ReportState.AVAILABLE
        or low == high
        or problem_id not in available
        or low not in roster
        or high not in roster
    ):
        raise SimilarityPairNotFoundError
    table = arena_similarity_pairs
    row = (
        await session.execute(
            select(table.c.score, table.c.submission_low_id, table.c.submission_high_id).where(
                table.c.problem_set_id == scope.set_id,
                table.c.problem_id == problem_id,
                table.c.user_low_id == low,
                table.c.user_high_id == high,
            )
        )
    ).one_or_none()
    if row is None:
        raise SimilarityPairNotFoundError
    found = await _load_witnesses(session, (row.submission_low_id, row.submission_high_id))
    left_row, right_row = found.get(row.submission_low_id), found.get(row.submission_high_id)
    if left_row is None or right_row is None:
        raise SimilarityPairNotFoundError
    for witness_row, owner in ((left_row, low), (right_row, high)):
        if (
            witness_row["problem_set_id"] != scope.set_id
            or witness_row["problem_id"] != problem_id
            or witness_row["user_id"] != owner
        ):
            raise SimilarityPairNotFoundError
    languages = {left_row["language_id"], right_row["language_id"]}
    if len(languages) != 1 or not languages <= SUPPORTED_LANGUAGE_IDS:
        raise SimilarityPairNotFoundError
    return StoredPair(problem_id, float(row.score), _witness(left_row), _witness(right_row))


async def load_pair_evidence(
    session: AsyncSession,
    scope: ReportScope,
    *,
    roster: dict[str, str],
    problem_id: str,
    user_a: str,
    user_b: str,
) -> PairEvidence:
    """Resolve a pair and prepare its screen: median, color position and diff.

    Args:
        session: Active database session (read-only).
        scope: The authorized scope for the set named in the URL.
        roster: The active roster read for this request.
        problem_id: The live problem id from the URL.
        user_a: One participant, in any order.
        user_b: The other participant.

    Returns:
        The evidence for the two-panel screen.

    Raises:
        SimilarityPairNotFoundError: As :func:`resolve_stored_pair`.
    """
    pair = await resolve_stored_pair(session, scope, roster=roster, problem_id=problem_id, user_a=user_a, user_b=user_b)
    # The median does not depend on the reading parameters, only on the roster.
    report = await build_report(session, scope, RequestedParameters(), roster=roster)
    problem = next(
        item for item in (report.reading.problems if report.reading else ()) if item.problem_id == problem_id
    )
    frozen = next(row for row in scope.composition if row.problem_id == problem_id)
    left, right = pair.left.submitted_at, pair.right.submitted_at
    earlier: EarlierSide = "simultaneous" if left == right else ("left" if left < right else "right")
    return PairEvidence(
        pair=pair,
        arena_number=frozen.arena_number,
        problem_title=frozen.title,
        median_score=problem.median_score,
        intensity=scale_intensity(pair.score, problem.median_score),
        scale_state=problem.scale_state,
        earlier=earlier,
        diff=build_pair_diff(pair.left.source_code, pair.right.source_code),
    )
