#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""One streamed read of a page's submission history for the full badge pass (#322).

Every per-user badge family of a full pass reads the same thing: the users'
submissions, in ``(created_at, id)`` order, with their current judgments. This
module reads it once per page of users, with a server-side cursor and a fixed
``yield_per``, and yields one :class:`SubmissionRecord` per submission, so no
user's history is ever materialized.

A record carries every non-superseded judgment row at the submission's newest
non-superseded ``created_at``, in judgment-id order (D1), and each family derives
its own selection from them exactly as its own loader did:

* the **single active** judgment (``load_user_attempts``, ``load_pair_history``)
  is the one with the largest id;
* the ``ac_join`` rows (events, streak days, languages) are the DONE Accepted
  ones, a submission with tied AC judgments counting once per row, and the
  events among them are those with a ``finished_at``;
* the non-AC events are the DONE rows with another verdict and a ``finished_at``;
* This Is the Way reads every DONE row with a verdict.

A record also carries its set window -- ``(starts_on, deadline)`` -- when the
submission is eligible for PHOTO_FINISH and EARLY_BIRD: submitted through a set
that still holds the problem, by a user currently ACTIVE in the set's class. Each
row brings its set, link and membership, so no map of sets, links or memberships
is built in Python. The full pass joins the staged ``badge_pass_members``.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Collection
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_problem_set_problems as _links
from shared.db_schema.arena import arena_problem_sets as _sets
from shared.db_schema.arena import arena_submission_judgments as _judgments
from shared.db_schema.arena import arena_submissions as _submissions
from shared.db_schema.arena import arena_users as _users
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.arena_badge_data import as_utc, user_submissions
from shared.services.arena_badge_history_sql import page_history_select, unit_history_select
from shared.services.arena_badge_population_sources import pass_members
from shared.services.arena_badge_read_ranges import read_units
from shared.services.arena_query_helpers import active_arena_judgment_subquery, active_class_members_subquery

__all__ = ["HISTORY_YIELD_PER", "JudgmentRow", "SubmissionRecord", "stream_history"]

# Rows fetched per round trip of the history cursor.
HISTORY_YIELD_PER = 5000

_DONE = JudgmentStatus.DONE.value
_AC = Verdict.AC.value


@dataclass(frozen=True)
class JudgmentRow:
    """One non-superseded judgment at a submission's newest ``created_at``."""

    judgment_id: str
    status: str
    verdict: str | None
    finished_at: datetime | None
    wall_ms: int | None
    memory_kb: int | None

    @property
    def is_accepted(self) -> bool:
        """Return whether this row is a DONE Accepted -- an ``ac_join`` row."""
        return self.status == _DONE and self.verdict == _AC


@dataclass(frozen=True)
class SubmissionRecord:
    """One submission of the page, with its current judgments and set window."""

    user_id: str
    submission_id: str
    problem_id: str
    problem_set_id: str | None
    language_id: str
    created_at: datetime
    country_code: str | None
    subdivision_code: str | None
    judgments: tuple[JudgmentRow, ...]
    set_window: tuple[datetime | None, datetime | None] | None

    @property
    def active(self) -> JudgmentRow | None:
        """Return the single active judgment: the newest, the largest id breaking a tie."""
        return self.judgments[-1] if self.judgments else None


def _members(staged: bool) -> Any:
    """Return the ACTIVE ``(class_id, user_id)`` memberships to join, staged or live.

    The full pass reads ``badge_pass_members``, staged and analyzed once per pass
    (``arena_badge_population_sources``). The live aggregate is estimated at a
    handful of rows whatever the table size, and joined into this read PostgreSQL
    nests a loop over every membership for every submission: on ``users33k``,
    122 million rows filtered per page. It is the standalone reader's fallback,
    correct on any database and meant for small ones.
    """
    return pass_members if staged else active_class_members_subquery().subquery()


def _history_select(user_ids: Collection[str], *, staged_members: bool, dialect: str = "postgresql") -> Any:
    """Return the page's history rows in ``(user, created_at, submission, judgment)`` order.

    The full pass on PostgreSQL reads through the page's own keys
    (:func:`~shared.services.arena_badge_history_sql.page_history_select`): the
    general form below scans both whole tables per page at scale. SQLite, which has
    no ``LATERAL``, and the standalone reader keep the general form; both return
    the same rows.
    """
    if staged_members and dialect == "postgresql":
        return page_history_select(user_ids)
    active = active_arena_judgment_subquery(user_submissions(user_ids))
    members = _members(staged_members)
    return (
        select(
            _submissions.c.user_id,
            _submissions.c.id,
            _submissions.c.problem_id,
            _submissions.c.problem_set_id,
            _submissions.c.language_id,
            _submissions.c.created_at,
            _users.c.country_code,
            _users.c.subdivision_code,
            _judgments.c.id.label("judgment_id"),
            _judgments.c.status,
            _judgments.c.final_verdict,
            _judgments.c.finished_at,
            _judgments.c.max_wall_time_ms,
            _judgments.c.max_memory_kb,
            _sets.c.starts_on,
            _sets.c.deadline,
            _links.c.problem_id.label("linked"),
            members.c.user_id.label("member"),
        )
        .select_from(
            _submissions.join(_users, _users.c.id == _submissions.c.user_id)
            .outerjoin(active, active.c.submission_id == _submissions.c.id)
            .outerjoin(
                _judgments,
                and_(
                    _judgments.c.submission_id == _submissions.c.id,
                    _judgments.c.created_at == active.c.max_created_at,
                    _judgments.c.status != JudgmentStatus.SUPERSEDED.value,
                ),
            )
            .outerjoin(_sets, _sets.c.id == _submissions.c.problem_set_id)
            .outerjoin(
                _links,
                and_(
                    _links.c.problem_set_id == _submissions.c.problem_set_id,
                    _links.c.problem_id == _submissions.c.problem_id,
                ),
            )
            .outerjoin(
                members, and_(members.c.class_id == _sets.c.class_id, members.c.user_id == _submissions.c.user_id)
            )
        )
        .where(_submissions.c.user_id.in_(list(user_ids)))
        .order_by(_submissions.c.user_id, _submissions.c.created_at, _submissions.c.id, _judgments.c.id)
    )


def _record(rows: list[Any]) -> SubmissionRecord:
    """Fold the rows of one submission into its record."""
    first = rows[0]
    eligible = first.problem_set_id is not None and first.linked is not None and first.member is not None
    window = (
        (as_utc(first.starts_on) if first.starts_on else None, as_utc(first.deadline) if first.deadline else None)
        if eligible
        else None
    )
    judgments = tuple(
        JudgmentRow(
            judgment_id=row.judgment_id,
            status=row.status,
            verdict=row.final_verdict,
            finished_at=as_utc(row.finished_at) if row.finished_at else None,
            wall_ms=row.max_wall_time_ms,
            memory_kb=row.max_memory_kb,
        )
        for row in rows
        if row.judgment_id is not None
    )
    return SubmissionRecord(
        user_id=first.user_id,
        submission_id=first.id,
        problem_id=first.problem_id,
        problem_set_id=first.problem_set_id,
        language_id=first.language_id,
        created_at=as_utc(first.created_at),
        country_code=first.country_code,
        subdivision_code=first.subdivision_code,
        judgments=judgments,
        set_window=window,
    )


async def stream_history(
    session: AsyncSession,
    user_ids: Collection[str],
    *,
    yield_per: int | None = None,
    staged_members: bool = False,
) -> AsyncGenerator[SubmissionRecord]:
    """Yield every submission of ``user_ids`` as a record, user by user, in canonical order.

    On PostgreSQL with the pass staged, the page is read in bounded units
    (``arena_badge_read_ranges.read_units``): runs of users read whole, and each
    heavy user's ``created_at`` intervals in order. The units partition the page's
    history and follow its order, so the records are the same as one read's.

    Args:
        session: Active async session. Nothing else may run on it until the
            iteration ends.
        user_ids: The page's users, in the database's order; at most one page,
            so the IN list is bounded.
        yield_per: Rows per fetch; defaults to :data:`HISTORY_YIELD_PER`.
        staged_members: Whether the pass has staged its inputs, as the full pass
            has: ``badge_pass_members`` and, on PostgreSQL,
            ``badge_pass_read_ranges``. Without them the read joins the live
            membership aggregate, which is correct but plans badly at scale
            (:func:`_members`).

    Yields:
        One record per submission, a user's records contiguous and in
        ``(created_at, id)`` order.
    """
    if not user_ids:
        return
    fetch = yield_per or HISTORY_YIELD_PER
    if not (staged_members and session.get_bind().dialect.name == "postgresql"):
        statement = _history_select(user_ids, staged_members=staged_members, dialect="general")
        async with aclosing(_stream(session, statement.execution_options(yield_per=fetch))) as records:
            async for record in records:
                yield record
        return
    # ``aclosing``: closing this stream early closes the active read and the unit iterator before it
    # returns, so the read's savepoint is rolled back then, not whenever the generator is collected.
    async with aclosing(read_units(session, list(user_ids))) as units:
        async for unit in units:
            statement = unit_history_select(unit).execution_options(yield_per=fetch, badge_history_unit=unit.key)
            async with aclosing(_stream(session, statement)) as records:
                async for record in records:
                    yield record


async def _stream(session: AsyncSession, statement: Any) -> AsyncGenerator[SubmissionRecord]:
    """Yield the records of one read, a submission's rows folded together."""
    # The read runs in a savepoint that is rolled back when it ends. Closing the
    # result does not close asyncpg's portal, which lives until its transaction
    # ends and holds the tables it reads, so the pass could not drop its staged
    # tables afterwards; rolling back the savepoint drops the portal. The read
    # writes nothing, so the rollback undoes nothing. A unit's rows never continue
    # in the next unit, so its last submission is complete when it ends.
    savepoint = await session.begin_nested()
    try:
        result = await session.stream(statement)
        pending: list[Any] = []
        async for row in result:
            if pending and row.id != pending[0].id:
                yield _record(pending)
                pending = []
            pending.append(row)
        if pending:
            yield _record(pending)
        await result.close()
    finally:
        await savepoint.rollback()
