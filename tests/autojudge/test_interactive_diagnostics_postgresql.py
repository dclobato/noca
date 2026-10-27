#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Interactive diagnostics history on real PostgreSQL (#339).

SQLite accepts loosely typed ``INSERT ... SELECT`` parameters and does not
enforce every constraint the migration creates, so the claim-conditional
dispatch insert, the case rows, and the owner cascade are exercised here too.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from _autojudge_db_seeds import _make_arena_user, _make_language
from sqlalchemy import Insert, delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlalchemy.pool import NullPool
from test_custom_validator_submission import _result

from arena.config import settings
from arena.database import create_engine
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from autojudge.db import open_db
from autojudge.interactive_metrics import CaseAttemptTiming, InteractiveTraffic
from autojudge.types import QueueEntry
from shared.db_schema import (
    arena_problems,
    arena_submission_judgments,
    arena_submissions,
    arena_users,
    judge_case_attempts,
    judge_dispatches,
)
from shared.enumerations import (
    DispatchState,
    JudgmentStatus,
    ProblemValidatorType,
    QueueEntrySource,
    Verdict,
)
from tests.conftest import skip_unless_schema_at_head
from web.models.language import Language

pytestmark = pytest.mark.asyncio

FIRST_TOKEN = "worker-pg:attempt-1"
SECOND_TOKEN = "worker-pg:attempt-2"


@pytest_asyncio.fixture
async def arena_judgment() -> AsyncIterator[tuple[AsyncEngine, str]]:
    """Commit one queued interactive Arena judgment and remove everything afterwards.

    Yields:
        tuple: The engine and the judgment id.
    """
    engine = create_engine(settings.db_url, poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    suffix = uuid.uuid4().hex[:8]
    ids: dict[str, str] = {}
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise unwrapped errors here
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        await skip_unless_schema_at_head(connection, safe_url)
        await connection.close()

        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            language = _make_language(session, lang_id=f"diagnostics-{suffix}")
            user = _make_arena_user(session)
            await session.flush()
            problem = ArenaProblem(
                arena_number=2_000_000_000 + int(suffix[:6], 16) % 1_000_000,
                title=f"Diagnostics {suffix}",
                owner_id=user.id,
                problem_statement="<p>Guess.</p>",
                validator_type=ProblemValidatorType.INTERACTIVE,
            )
            session.add(problem)
            await session.flush()
            submission = ArenaSubmission(
                user_id=user.id,
                problem_id=problem.id,
                language_id=language.id,
                source_code="print(1)",
                source_hash="0" * 64,
                source_size_bytes=8,
            )
            session.add(submission)
            await session.flush()
            judgment = ArenaSubmissionJudgment(submission_id=submission.id, status=JudgmentStatus.QUEUED.value)
            session.add(judgment)
            await session.flush()
            ids = {
                "user": user.id,
                "problem": problem.id,
                "language": language.id,
                "submission": submission.id,
                "judgment": judgment.id,
            }
            await session.commit()

        yield engine, ids["judgment"]
    finally:
        try:
            if ids:
                async with engine.begin() as conn:
                    await conn.execute(delete(arena_submissions).where(arena_submissions.c.id == ids["submission"]))
                    await conn.execute(delete(arena_problems).where(arena_problems.c.id == ids["problem"]))
                    await conn.execute(delete(arena_users).where(arena_users.c.id == ids["user"]))
                    await conn.execute(delete(Language.__table__).where(Language.__table__.c.id == ids["language"]))
        finally:
            await engine.dispose()


@pytest.mark.real_db
async def test_a_requeued_arena_judgment_keeps_both_dispatches_until_it_is_deleted(
    arena_judgment: tuple[AsyncEngine, str],
) -> None:
    engine, judgment_id = arena_judgment
    now = datetime.now(UTC)
    result = replace(_result(Verdict.AC), traffic=InteractiveTraffic(3, 2, 30, 20), wall_time_ms=40)

    async with open_db(engine) as db:
        await db.set_arena_judgment_dispatched(judgment_id, "worker-pg", FIRST_TOKEN)
        first = await db.open_judge_dispatch(
            domain="arena", owner_id=judgment_id, attempt_token=FIRST_TOKEN, queue_entry=QueueEntry()
        )
        await db.insert_interactive_attempt(
            domain="arena",
            owner_id=judgment_id,
            attempt_number=1,
            test_case_ordinal=1,
            result=result,
            attempt_token=FIRST_TOKEN,
            case_timing=CaseAttemptTiming(first, now - timedelta(seconds=1), now, 1000, 20),
        )
        await db.set_arena_judgment_dispatched(judgment_id, "worker-pg", SECOND_TOKEN)
        second = await db.open_judge_dispatch(
            domain="arena",
            owner_id=judgment_id,
            attempt_token=SECOND_TOKEN,
            queue_entry=QueueEntry(requeued_at=now, requeue_count=1),
        )
        await db.close_judge_dispatch(SECOND_TOKEN, "finished")

    async with engine.connect() as conn:
        rows = {
            row.id: row
            for row in await conn.execute(
                select(judge_dispatches).where(judge_dispatches.c.arena_judgment_id == judgment_id)
            )
        }
        assert rows[first].state == DispatchState.ABANDONED
        assert rows[first].finished_at is None
        assert rows[second].state == DispatchState.COMPLETED
        assert rows[second].queued_at_source == QueueEntrySource.REAPER_REQUEUE
        assert rows[second].queued_at == now
        [case] = (
            await conn.execute(select(judge_case_attempts).where(judge_case_attempts.c.dispatch_id == first))
        ).all()
        assert (case.user_lines, case.validator_bytes, case.wall_time_ms) == (3, 20, 40)

    async with engine.begin() as conn:
        await conn.execute(delete(arena_submission_judgments).where(arena_submission_judgments.c.id == judgment_id))
    async with engine.connect() as conn:
        for table in (judge_dispatches, judge_case_attempts):
            assert (
                await conn.execute(
                    select(func.count()).select_from(table).where(table.c.id.in_([first, second, case.id]))
                )
            ).scalar_one() == 0


class _PauseAfterDispatchInsert:
    """Connection proxy that stops after inserting a dispatch row, before the abandon step."""

    def __init__(self, connection: object) -> None:
        self._connection = connection
        self.inserted = asyncio.Event()
        self.resume = asyncio.Event()

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)

    async def execute(self, statement: object, *args: object, **kwargs: object) -> object:
        result = await self._connection.execute(statement, *args, **kwargs)  # type: ignore[attr-defined]
        if isinstance(statement, Insert) and statement.table is judge_dispatches:
            self.inserted.set()
            await self.resume.wait()
        return result


@pytest.mark.real_db
async def test_a_superseded_open_cannot_abandon_its_successor(arena_judgment: tuple[AsyncEngine, str]) -> None:
    """A takes over between A's insert and its abandon step: A must not abandon B (#339 review)."""
    engine, judgment_id = arena_judgment
    async with open_db(engine) as setup:
        await setup.set_arena_judgment_dispatched(judgment_id, "worker-pg", FIRST_TOKEN)

    async with open_db(engine) as db_a, open_db(engine) as db_b:
        paused = _PauseAfterDispatchInsert(db_a._conn)
        db_a._conn = paused  # type: ignore[assignment]
        opening_a = asyncio.create_task(
            db_a.open_judge_dispatch(
                domain="arena", owner_id=judgment_id, attempt_token=FIRST_TOKEN, queue_entry=QueueEntry()
            )
        )
        await asyncio.wait_for(paused.inserted.wait(), timeout=5)

        async def take_over() -> str:
            await db_b.set_arena_judgment_dispatched(judgment_id, "worker-pg", SECOND_TOKEN)
            return await db_b.open_judge_dispatch(
                domain="arena", owner_id=judgment_id, attempt_token=SECOND_TOKEN, queue_entry=QueueEntry()
            )

        opening_b = asyncio.create_task(take_over())
        # B's claim waits on A's lock, so it cannot finish while A is paused.
        await asyncio.sleep(0.5)
        assert not opening_b.done()
        paused.resume.set()
        first, second = await asyncio.wait_for(asyncio.gather(opening_a, opening_b), timeout=10)

    async with engine.connect() as conn:
        rows = {
            row.id: row.state
            for row in await conn.execute(
                select(judge_dispatches).where(judge_dispatches.c.arena_judgment_id == judgment_id)
            )
        }
    assert rows == {first: DispatchState.ABANDONED, second: DispatchState.ACTIVE}


@pytest.mark.real_db
async def test_a_failed_diagnostics_insert_never_blocks_the_rest_of_the_job(
    arena_judgment: tuple[AsyncEngine, str],
) -> None:
    """A real statement error on a standalone case row is rolled back before propagating (#347, F9).

    PostgreSQL aborts the whole transaction after a failed statement; without the
    rollback, the retry's row and the dispatch close below would fail too.
    """
    from autojudge.standard_case_attempts import StandardCaseAttempt
    from shared.enumerations import CaseFailureReason

    engine, judgment_id = arena_judgment
    now = datetime.now(UTC)

    def attempt(dispatch_id: str, attempt_number: int, reason: CaseFailureReason | None) -> StandardCaseAttempt:
        return StandardCaseAttempt(dispatch_id, 1, attempt_number, now, now, 5, None, reason)

    async with open_db(engine) as db:
        await db.set_arena_judgment_dispatched(judgment_id, "worker-pg", FIRST_TOKEN)
        dispatch_id = await db.open_judge_dispatch(
            domain="arena", owner_id=judgment_id, attempt_token=FIRST_TOKEN, queue_entry=QueueEntry()
        )
        with pytest.raises(Exception, match="ck_judge_case_attempts_attempt_number"):
            # attempt_number 3 violates the CHECK constraint: a real statement failure.
            await db.record_standard_case_attempt(
                attempt(dispatch_id, 3, CaseFailureReason.ISOLATE_RUNTIME),
                domain="arena",
                owner_id=judgment_id,
                attempt_token=FIRST_TOKEN,
            )
        await db.record_standard_case_attempt(
            attempt(dispatch_id, 2, CaseFailureReason.INTERNAL_ERROR),
            domain="arena",
            owner_id=judgment_id,
            attempt_token=FIRST_TOKEN,
        )
        await db.close_judge_dispatch(FIRST_TOKEN, "finished")

    async with engine.connect() as conn:
        [case] = (
            await conn.execute(select(judge_case_attempts).where(judge_case_attempts.c.dispatch_id == dispatch_id))
        ).all()
        assert (case.attempt_number, case.failure_reason) == (2, "internal_error")
        dispatch = (await conn.execute(select(judge_dispatches).where(judge_dispatches.c.id == dispatch_id))).one()
        assert dispatch.state == DispatchState.COMPLETED
        assert dispatch.judge_mode == "interactive"
