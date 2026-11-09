#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-owner retention of the judge diagnostics history (#358), on SQLite.

The PostgreSQL-only parts (advisory lock, ``SKIP LOCKED``, real cascade) are in
``test_judge_diagnostics_retention_postgresql.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Table, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shared.db_schema import (
    arena_submission_judgments,
    judge_case_attempts,
    judge_dispatches,
    solution_test_runs,
    submission_judgments,
)
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.judge_diagnostics_model import ReaperRequeueSummary
from shared.services.judge_diagnostics_reaper import prune_judge_diagnostics_cycle
from shared.services.judge_diagnostics_retention import RetentionDomain, prune_expired_batch
from shared.services.judge_diagnostics_view import build_judgment_diagnostics, load_reaper_requeue_counts
from tests.interactive_diagnostics_seeds import insert_cases, make_interactive_contest_judgment
from web.models.contest import Contest
from web.models.users import User

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
RETENTION_DAYS = 90
CUTOFF = NOW - timedelta(days=RETENTION_DAYS)

_COLUMNS: dict[RetentionDomain, tuple[Table, str]] = {
    RetentionDomain.CONTEST: (submission_judgments, "submission_judgment_id"),
    RetentionDomain.ARENA: (arena_submission_judgments, "arena_judgment_id"),
    RetentionDomain.SOLUTION_TEST: (solution_test_runs, "solution_test_run_id"),
}


async def _owner(
    session: AsyncSession,
    domain: RetentionDomain,
    status: JudgmentStatus = JudgmentStatus.DONE,
    *,
    owner_id: str | None = None,
) -> str:
    """Insert a bare owner row of ``domain`` (SQLite enforces no foreign keys here)."""
    owner_id = owner_id or str(uuid.uuid4())
    values: dict[str, object] = {"id": owner_id, "status": status.value}
    if domain is RetentionDomain.SOLUTION_TEST:
        values |= {
            "problem_id": str(uuid.uuid4()),
            "language_id": "python3",
            "source_code": "print(1)",
            "source_hash": "0" * 64,
            "source_size_bytes": 8,
            "triggered_by_label": "test",
        }
    else:
        values["submission_id"] = str(uuid.uuid4())
    await session.execute(insert(_COLUMNS[domain][0]).values(**values))
    return owner_id


async def _dispatch(
    session: AsyncSession,
    domain: RetentionDomain,
    owner_id: str,
    *,
    days_ago: float,
    state: str = "completed",
    current: bool = False,
    cases: int = 2,
) -> str:
    """Insert a dispatch ``days_ago`` before :data:`NOW` with ``cases`` case rows.

    With ``current``, the owner's claim is set to this dispatch's token.
    """
    owner, column = _COLUMNS[domain]
    dispatch_id = str(uuid.uuid4())
    token = f"worker:{dispatch_id}"
    dispatched_at = NOW - timedelta(days=days_ago)
    await session.execute(
        insert(judge_dispatches).values(
            id=dispatch_id,
            judge_mode="standard",
            attempt_token=token,
            worker_id="worker",
            requeue_count=0,
            queued_at=dispatched_at,
            queued_at_source="created",
            dispatched_at=dispatched_at,
            finished_at=None if state == "active" else dispatched_at + timedelta(seconds=5),
            state=state,
            **{column: owner_id},
        )
    )
    await insert_cases(session, dispatch_id, [(n, 1, Verdict.AC) for n in range(1, cases + 1)], standard=True)
    if current:
        await session.execute(update(owner).where(owner.c.id == owner_id).values(attempt_token=token))
    return dispatch_id


async def _history(session: AsyncSession, domain: RetentionDomain, owner_id: str) -> tuple[int, int]:
    """Return ``(dispatches, case rows)`` recorded for one owner."""
    column = judge_dispatches.c[_COLUMNS[domain][1]]
    dispatch_ids = select(judge_dispatches.c.id).where(column == owner_id)
    dispatches = await session.scalar(select(func.count()).select_from(judge_dispatches).where(column == owner_id))
    cases = await session.scalar(
        select(func.count()).select_from(judge_case_attempts).where(judge_case_attempts.c.dispatch_id.in_(dispatch_ids))
    )
    return int(dispatches or 0), int(cases or 0)


async def _prune(session: AsyncSession, domain: RetentionDomain, **kwargs: object):  # type: ignore[no-untyped-def]
    batch = await prune_expired_batch(session, domain=domain, cutoff=CUTOFF, **kwargs)  # type: ignore[arg-type]
    await session.commit()
    return batch


@pytest.mark.parametrize("domain", list(RetentionDomain))
async def test_each_domain_deletes_an_expired_finished_owner_with_its_cases(
    session: AsyncSession, domain: RetentionDomain
) -> None:
    owner_id = await _owner(session, domain)
    await _dispatch(session, domain, owner_id, days_ago=120, state="abandoned")
    await _dispatch(session, domain, owner_id, days_ago=100)
    await session.commit()

    batch = await _prune(session, domain)

    assert (batch.owners, batch.dispatches, batch.case_rows) == (1, 2, 4)
    assert await _history(session, domain, owner_id) == (0, 0)


async def test_a_recent_dispatch_keeps_the_owner_s_whole_history(session: AsyncSession) -> None:
    domain = RetentionDomain.ARENA
    owner_id = await _owner(session, domain)
    await _dispatch(session, domain, owner_id, days_ago=200, state="abandoned")
    await _dispatch(session, domain, owner_id, days_ago=10)
    await session.commit()

    batch = await _prune(session, domain)

    assert batch.owners == 0
    assert await _history(session, domain, owner_id) == (2, 4)


async def test_a_dispatch_exactly_at_the_cutoff_is_kept(session: AsyncSession) -> None:
    domain = RetentionDomain.CONTEST
    owner_id = await _owner(session, domain)
    await _dispatch(session, domain, owner_id, days_ago=RETENTION_DAYS)
    await session.commit()

    assert (await _prune(session, domain)).owners == 0
    assert await _history(session, domain, owner_id) == (1, 2)


@pytest.mark.parametrize("status", [JudgmentStatus.QUEUED, JudgmentStatus.DISPATCHED, JudgmentStatus.JUDGING])
async def test_an_unfinished_owner_keeps_its_history_however_old(session: AsyncSession, status: JudgmentStatus) -> None:
    domain = RetentionDomain.CONTEST
    owner_id = await _owner(session, domain, status)
    await _dispatch(session, domain, owner_id, days_ago=150, state="active", current=True)
    await session.execute(
        update(submission_judgments).where(submission_judgments.c.id == owner_id).values(last_progress_at=NOW)
    )
    await session.commit()

    assert (await _prune(session, domain)).owners == 0
    assert await _history(session, domain, owner_id) == (1, 2)


async def test_an_arena_judgment_superseded_while_running_is_kept_until_its_dispatch_closes(
    session: AsyncSession,
) -> None:
    domain = RetentionDomain.ARENA
    owner_id = await _owner(session, domain, JudgmentStatus.SUPERSEDED)
    dispatch_id = await _dispatch(session, domain, owner_id, days_ago=100, state="active", current=True)
    await session.commit()

    assert (await _prune(session, domain)).owners == 0
    assert await _history(session, domain, owner_id) == (1, 2)

    await session.execute(
        update(judge_dispatches).where(judge_dispatches.c.id == dispatch_id).values(state="completed")
    )
    await session.commit()

    assert (await _prune(session, domain)).owners == 1
    assert await _history(session, domain, owner_id) == (0, 0)


async def test_an_active_dispatch_that_lost_the_claim_does_not_protect_a_finished_owner(
    session: AsyncSession,
) -> None:
    domain = RetentionDomain.CONTEST
    owner_id = await _owner(session, domain, JudgmentStatus.FAILED)
    await _dispatch(session, domain, owner_id, days_ago=130, state="active")
    await _dispatch(session, domain, owner_id, days_ago=120, current=True)
    await session.commit()

    assert (await _prune(session, domain)).owners == 1
    assert await _history(session, domain, owner_id) == (0, 0)


@pytest.mark.parametrize("status", [JudgmentStatus.FAILED, JudgmentStatus.DONE])
async def test_an_active_dispatch_holding_the_claim_protects_a_finished_owner(
    session: AsyncSession, status: JudgmentStatus
) -> None:
    domain = RetentionDomain.SOLUTION_TEST
    owner_id = await _owner(session, domain, status)
    await _dispatch(session, domain, owner_id, days_ago=100, state="active", current=True)
    await session.commit()

    assert (await _prune(session, domain)).owners == 0
    assert await _history(session, domain, owner_id) == (1, 2)


async def test_a_pass_prunes_only_its_own_domain(session: AsyncSession) -> None:
    owners = {}
    for domain in RetentionDomain:
        owners[domain] = await _owner(session, domain)
        await _dispatch(session, domain, owners[domain], days_ago=100)
    await session.commit()

    await _prune(session, RetentionDomain.CONTEST)

    assert await _history(session, RetentionDomain.CONTEST, owners[RetentionDomain.CONTEST]) == (0, 0)
    assert await _history(session, RetentionDomain.ARENA, owners[RetentionDomain.ARENA]) == (1, 2)
    assert await _history(session, RetentionDomain.SOLUTION_TEST, owners[RetentionDomain.SOLUTION_TEST]) == (1, 2)


async def test_the_cursor_and_limit_page_through_owners_in_id_order(session: AsyncSession) -> None:
    domain = RetentionDomain.ARENA
    ids = sorted(str(uuid.uuid4()) for _ in range(3))
    for owner_id in ids:
        await _owner(session, domain, owner_id=owner_id)
        await _dispatch(session, domain, owner_id, days_ago=100, cases=1)
    await session.commit()

    first = await _prune(session, domain, limit=2)
    assert (first.candidates_examined, first.last_candidate, first.owners) == (2, ids[1], 2)
    assert await _history(session, domain, ids[2]) == (1, 1)

    second = await _prune(session, domain, limit=2, after=first.last_candidate)
    assert (second.candidates_examined, second.last_candidate, second.owners) == (1, ids[2], 1)


async def test_a_cycle_pages_through_every_expired_owner(engine: AsyncEngine, session: AsyncSession) -> None:
    domain = RetentionDomain.SOLUTION_TEST
    ids = [await _owner(session, domain) for _ in range(5)]
    for owner_id in ids:
        await _dispatch(session, domain, owner_id, days_ago=100, cases=1)
    await session.commit()

    totals = await prune_judge_diagnostics_cycle(
        async_sessionmaker(engine, expire_on_commit=False),
        retention_days=RETENTION_DAYS,
        domains=[domain],
        stop_event=asyncio.Event(),
        batch_size=2,
        now=NOW,
    )

    assert (totals.owners, totals.dispatches, totals.case_rows) == (5, 5, 5)
    for owner_id in ids:
        assert await _history(session, domain, owner_id) == (0, 0)


async def test_a_pruned_judgment_reads_as_having_no_history(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    _submission_id, judgment_id = await make_interactive_contest_judgment(session, running_contest, team_user)
    await _dispatch(session, RetentionDomain.CONTEST, judgment_id, days_ago=100)
    await session.commit()

    batch = await _prune(session, RetentionDomain.CONTEST)

    assert batch.contest_ids == (str(running_contest.id),)
    diagnostics = await build_judgment_diagnostics(session, domain="contest", judgment_id=judgment_id, now=NOW)
    assert diagnostics is not None
    assert diagnostics.legacy is True
    assert not diagnostics.dispatches
    counts = await load_reaper_requeue_counts(session, domain="contest", judgments={judgment_id: "DONE"})
    assert counts == {judgment_id: ReaperRequeueSummary(None, False)}
