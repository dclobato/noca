#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The PostgreSQL page read returns exactly the general read's rows, in stream order (#322).

The full pass on PostgreSQL reads a page through its own keys
(``arena_badge_history_sql.page_history_select``); SQLite and the standalone
reader keep the general read. Both are run here on the same PostgreSQL data and
compared row for row, in order: the judgment selection (newest non-superseded
``created_at``, every tie, null when there is none), the submission order
(``created_at`` then id), and the set, link and membership columns. Edge cases
are built explicitly; random worlds and page splits cover the rest.
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submission_judgments, arena_submissions
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.arena_badge_history import _history_select, stream_history
from shared.services.arena_badge_population_sources import drop_pass_sources, stage_pass_sources
from tests.shared.badge_population_world import T0, World, _insert_user, build_world
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401
from tests.shared.test_arena_badge_user_pass import _busy_user

pytestmark = [pytest.mark.asyncio]

_NOW = T0 + timedelta(hours=3)
_Judgment = tuple[JudgmentStatus, Verdict | None, timedelta]


async def _rows(session: AsyncSession, users: list[str], form: str) -> list[tuple[Any, ...]]:
    """Return the rows of one form: ``postgresql`` (the page read) or ``general``."""
    statement = _history_select(users, staged_members=True, dialect="postgresql" if form == "postgresql" else form)
    return [tuple(row) for row in (await session.execute(statement)).all()]


async def _same_rows(session: AsyncSession, users: list[str], page_sizes: tuple[int, ...] = ()) -> list[Any]:
    """Assert both forms give the same rows, whole and split into pages; return them."""
    general = await _rows(session, users, "general")
    assert await _rows(session, users, "postgresql") == general
    for size in page_sizes:
        pages = [users[i : i + size] for i in range(0, len(users), size)]
        split = [row for page in pages for row in await _rows(session, page, "postgresql")]
        assert split == general, f"pages of {size}"
    return general


async def _submit(
    session: AsyncSession,
    world: World,
    user: str,
    at: datetime,
    judgments: list[_Judgment],
    *,
    set_id: str | None = None,
) -> str:
    """Insert one submission at ``at`` with judgments created at ``at + offset``."""
    submission = str(uuid.uuid4())
    await session.execute(
        arena_submissions.insert().values(
            id=submission,
            user_id=user,
            problem_id=world.problems[0],
            language_id=world.language_id,
            problem_set_id=set_id,
            source_code="print()",
            source_hash=submission,
            source_size_bytes=7,
            created_at=at,
        )
    )
    for status, verdict, offset in judgments:
        await session.execute(
            arena_submission_judgments.insert().values(
                id=str(uuid.uuid4()),
                submission_id=submission,
                status=status.value,
                autojudge_verdict=verdict.value if verdict else None,
                final_verdict=verdict.value if verdict else None,
                finished_at=at + offset if status is JudgmentStatus.DONE else None,
                created_at=at + offset,
            )
        )
    return submission


async def _users(session: AsyncSession) -> list[str]:
    return sorted(set((await session.execute(select(arena_submissions.c.user_id))).scalars()))


async def test_every_judgment_shape_reads_the_same(postgres_badge_session: AsyncSession) -> None:  # noqa: F811
    session = postgres_badge_session
    world = await build_world(session, random.Random(41), now=_NOW, crowd=21)
    user = await _insert_user(session)
    at = T0 + timedelta(days=1)
    done, superseded = JudgmentStatus.DONE, JudgmentStatus.SUPERSEDED
    second = timedelta(seconds=1)
    shapes: list[list[_Judgment]] = [
        [(done, Verdict.AC, timedelta()), (done, Verdict.WA, timedelta())],  # tied at the newest created_at
        [(done, Verdict.AC, timedelta()), (superseded, Verdict.WA, second)],  # a superseded row is newer
        [(done, Verdict.WA, timedelta()), (done, Verdict.AC, second)],  # the newer one wins, alone
        [(superseded, Verdict.AC, timedelta())],  # superseded only: one null-judgment row
        [(JudgmentStatus.JUDGING, None, timedelta())],  # pending
        [(JudgmentStatus.FAILED, None, timedelta())],  # failed
        [],  # never judged
        [(done, Verdict.AC, timedelta()), (done, Verdict.AC, timedelta()), (done, Verdict.RE, timedelta())],
    ]
    for index, shape in enumerate(shapes):
        await _submit(session, world, user, at + timedelta(minutes=index), shape)
    twin = at + timedelta(hours=1)  # two submissions at one instant: the id breaks the tie
    await _submit(session, world, user, twin, [(done, Verdict.WA, timedelta())])
    await _submit(session, world, user, twin, [(done, Verdict.AC, timedelta())])
    nobody = await _insert_user(session)  # a page user with no submission at all
    await stage_pass_sources(session)
    try:
        users = sorted([*await _users(session), nobody])
        rows = await _same_rows(session, users, page_sizes=(1, 2, 7))
        mine = [row for row in rows if row[0] == user]
        assert len(mine) == 2 + 1 + 1 + 1 + 1 + 1 + 1 + 3 + 1 + 1  # one row per current judgment, or one null row
        assert any(row[-1] is not None for row in rows), "the world has eligible set submissions"
    finally:
        await drop_pass_sources(session)


@pytest.mark.parametrize("seed", range(6))
async def test_random_worlds_read_the_same_in_any_page_split(
    postgres_badge_session: AsyncSession,  # noqa: F811
    seed: int,
) -> None:
    session = postgres_badge_session
    rng = random.Random(7100 + seed)
    world = await build_world(session, rng, now=_NOW, crowd=21)
    for _ in range(2):
        await _busy_user(session, world, rng)
    await stage_pass_sources(session)
    try:
        await _same_rows(session, await _users(session), page_sizes=(1, 3))
    finally:
        await drop_pass_sources(session)


async def test_the_full_pass_streams_the_page_read_on_postgresql(
    postgres_badge_session: AsyncSession,  # noqa: F811
) -> None:
    """``stream_history`` with staged members uses the page read here, and its records match at any fetch size."""
    session = postgres_badge_session
    rng = random.Random(7200)
    world = await build_world(session, rng, now=_NOW, crowd=21)
    await _busy_user(session, world, rng)
    await stage_pass_sources(session)
    try:
        users = await _users(session)
        captured: list[str] = []
        from sqlalchemy import event

        def listener(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
            captured.append(statement)

        event.listen(session.get_bind(), "before_cursor_execute", listener)
        try:
            records = [
                [r async for r in stream_history(session, users, yield_per=size, staged_members=True)]
                for size in (1, 2, None)
            ]
        finally:
            event.remove(session.get_bind(), "before_cursor_execute", listener)
        assert records[0] == records[1] == records[2]
        assert any("unnest" in statement and "LATERAL" in statement for statement in captured)
        live = [r async for r in stream_history(session, users, yield_per=3)]  # the standalone, general read
        assert records[0] == live
    finally:
        await drop_pass_sources(session)
