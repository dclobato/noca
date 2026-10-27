#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Reaper requeue count of the admin submission lists (#348)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus
from shared.services.judge_diagnostics_model import ReaperRequeueSummary, reaper_requeue_summary
from shared.services.judge_diagnostics_view import load_reaper_requeue_counts
from tests.interactive_diagnostics_seeds import insert_dispatch, make_interactive_contest_judgment
from web.models.contest import Contest
from web.models.users import User

OWNER = "submission_judgment_id"


# ── Pure rule ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("max_count", "status", "expected"),
    [
        (0, "DONE", ReaperRequeueSummary(0, False)),
        (2, "FAILED", ReaperRequeueSummary(2, False)),
        (1, "SUPERSEDED", ReaperRequeueSummary(1, False)),
        (1, "JUDGING", ReaperRequeueSummary(1, True)),
        (0, "DISPATCHED", ReaperRequeueSummary(0, True)),
        (None, "QUEUED", ReaperRequeueSummary(0, True)),
        (None, "DONE", ReaperRequeueSummary(None, False)),
        (None, "FAILED", ReaperRequeueSummary(None, False)),
        (None, "JUDGING", ReaperRequeueSummary(None, False)),
        (None, None, ReaperRequeueSummary(None, False)),
    ],
)
def test_the_list_rule(max_count: int | None, status: str | None, expected: ReaperRequeueSummary) -> None:
    assert reaper_requeue_summary(max_count, status) == expected


# ── Query ──────────────────────────────────────────────────────────────────


@contextmanager
def _count_statements(session: AsyncSession) -> Iterator[list[str]]:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    engine = session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def _judgment(
    session: AsyncSession, contest: Contest, team: User, status: JudgmentStatus = JudgmentStatus.DONE
) -> str:
    _submission_id, judgment_id = await make_interactive_contest_judgment(session, contest, team, status=status)
    return judgment_id


async def _dispatch(session: AsyncSession, judgment_id: str, *, requeue_count: int, **values: Any) -> None:
    values.setdefault("state", "completed")
    await insert_dispatch(session, owner_column=OWNER, owner_id=judgment_id, requeue_count=requeue_count, **values)


async def test_zero_one_and_several_requeues(session: AsyncSession, running_contest: Contest, team_user: User) -> None:
    none, once, several = [await _judgment(session, running_contest, team_user) for _ in range(3)]
    await _dispatch(session, none, requeue_count=0)
    await _dispatch(session, once, requeue_count=0, state="abandoned", end_reason="superseded", duration_s=None)
    await _dispatch(session, once, requeue_count=1, started_offset_s=100, queued_at_source="reaper_requeue")
    for count in range(4):
        await _dispatch(session, several, requeue_count=count, started_offset_s=100 * count)
    await session.commit()

    counts = await load_reaper_requeue_counts(
        session, domain="contest", judgments={none: "DONE", once: "DONE", several: "DONE"}
    )

    assert counts == {
        none: ReaperRequeueSummary(0, False),
        once: ReaperRequeueSummary(1, False),
        several: ReaperRequeueSummary(3, False),
    }


async def test_a_dead_worker_whose_first_dispatch_was_abandoned_counts_the_requeue(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    judgment_id = await _judgment(session, running_contest, team_user)
    await _dispatch(session, judgment_id, requeue_count=0, state="abandoned", end_reason="superseded", duration_s=None)
    await _dispatch(
        session,
        judgment_id,
        requeue_count=1,
        started_offset_s=300,
        queued_at_source="reaper_requeue",
        end_reason="verdict",
        current=True,
    )
    await session.commit()

    counts = await load_reaper_requeue_counts(session, domain="contest", judgments={judgment_id: "DONE"})

    assert counts[judgment_id] == ReaperRequeueSummary(1, False)


async def test_a_later_dispatch_with_a_rebuilt_count_does_not_lower_it(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """Reconcile rebuilds a lost queue hash with count 0; the maximum keeps the earlier requeues."""
    judgment_id = await _judgment(session, running_contest, team_user)
    await _dispatch(session, judgment_id, requeue_count=2, state="abandoned", end_reason="superseded", duration_s=None)
    await _dispatch(session, judgment_id, requeue_count=0, started_offset_s=100)
    await session.commit()

    counts = await load_reaper_requeue_counts(session, domain="contest", judgments={judgment_id: "DONE"})

    assert counts[judgment_id].count == 2


async def test_running_and_queued_judgments_are_provisional(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    running = await _judgment(session, running_contest, team_user, JudgmentStatus.JUDGING)
    queued = await _judgment(session, running_contest, team_user, JudgmentStatus.QUEUED)
    await _dispatch(session, running, requeue_count=1, state="active", duration_s=None, current=True)
    await session.commit()

    counts = await load_reaper_requeue_counts(
        session, domain="contest", judgments={running: JudgmentStatus.JUDGING, queued: JudgmentStatus.QUEUED}
    )

    assert counts[running] == ReaperRequeueSummary(1, True)
    assert counts[queued] == ReaperRequeueSummary(0, True)


async def test_judgments_without_history_are_not_available_never_zero(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    done = await _judgment(session, running_contest, team_user)
    failed = await _judgment(session, running_contest, team_user, JudgmentStatus.FAILED)
    await session.commit()

    counts = await load_reaper_requeue_counts(session, domain="contest", judgments={done: "DONE", failed: "FAILED"})

    assert counts[done] == ReaperRequeueSummary(None, False)
    assert counts[failed] == ReaperRequeueSummary(None, False)


async def test_the_domains_do_not_see_each_other(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    judgment_id = await _judgment(session, running_contest, team_user)
    await _dispatch(session, judgment_id, requeue_count=2)
    await session.commit()

    counts = await load_reaper_requeue_counts(session, domain="arena", judgments={judgment_id: "DONE"})

    assert counts[judgment_id].count is None


async def test_one_query_per_page_and_none_for_an_empty_page(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    judgments = [await _judgment(session, running_contest, team_user) for _ in range(5)]
    for index, judgment_id in enumerate(judgments):
        await _dispatch(session, judgment_id, requeue_count=index)
        await _dispatch(session, judgment_id, requeue_count=index, started_offset_s=100)
    await session.commit()

    with _count_statements(session) as statements:
        counts = await load_reaper_requeue_counts(session, domain="contest", judgments=dict.fromkeys(judgments, "DONE"))
        empty = await load_reaper_requeue_counts(session, domain="contest", judgments={})

    assert [counts[judgment_id].count for judgment_id in judgments] == [0, 1, 2, 3, 4]
    assert empty == {}
    assert len(statements) == 1
    assert "judge_case_attempts" not in statements[0]
    assert "GROUP BY" in statements[0].upper()
