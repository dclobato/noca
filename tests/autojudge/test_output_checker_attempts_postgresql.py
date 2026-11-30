#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker attempt writes against a concurrent takeover, on real PostgreSQL (#8).

A stale attempt must never erase the diagnostics of the attempt that took its
judgment over: the writer holds the owner row locked from its claim check to its
commit, so a takeover waits for it instead of interleaving.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import Delete, select
from sqlalchemy.ext.asyncio import AsyncEngine
from test_interactive_diagnostics_postgresql import FIRST_TOKEN, SECOND_TOKEN, arena_judgment  # noqa: F401

from autojudge.checker_case import CheckerAttemptRecord
from autojudge.checker_runner import CheckerAttemptResult
from autojudge.checker_verdict import CheckerClassification, CheckerOutcomeKind
from autojudge.db import open_db
from shared.db_schema import arena_submission_output_checker_attempts
from shared.enumerations import OutputCheckerFailureReason, Verdict

pytestmark = pytest.mark.asyncio


class _PauseAfterAttemptDelete:
    """Connection proxy that stops right after the writer's delete, before its insert."""

    def __init__(self, connection: object) -> None:
        self._connection = connection
        self.deleted = asyncio.Event()
        self.resume = asyncio.Event()

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)

    async def execute(self, statement: object, *args: object, **kwargs: object) -> object:
        result = await self._connection.execute(statement, *args, **kwargs)  # type: ignore[attr-defined]
        if isinstance(statement, Delete) and statement.table is arena_submission_output_checker_attempts:
            self.deleted.set()
            await self.resume.wait()
        return result


def _record(verdict: Verdict | None) -> CheckerAttemptRecord:
    classification = (
        CheckerClassification(CheckerOutcomeKind.VERDICT, verdict=verdict)
        if verdict is not None
        else CheckerClassification(CheckerOutcomeKind.CRASH, failure_reason=OutputCheckerFailureReason.SIGNAL)
    )
    return CheckerAttemptRecord(test_case_ordinal=1, attempt_number=1, result=CheckerAttemptResult(classification))


@pytest.mark.real_db
async def test_a_takeover_waits_for_a_stale_write_and_its_rows_win(
    arena_judgment: tuple[AsyncEngine, str],  # noqa: F811
) -> None:
    engine, judgment_id = arena_judgment
    async with open_db(engine) as setup:
        await setup.set_arena_judgment_dispatched(judgment_id, "worker-pg", FIRST_TOKEN)

    async with open_db(engine) as db_a, open_db(engine) as db_b:
        paused = _PauseAfterAttemptDelete(db_a._conn)
        db_a._conn = paused  # type: ignore[assignment]
        writing_a = asyncio.create_task(
            db_a.record_output_checker_attempt(
                _record(None), target="arena", owner_id=judgment_id, attempt_token=FIRST_TOKEN
            )
        )
        await asyncio.wait_for(paused.deleted.wait(), timeout=5)

        async def take_over() -> None:
            await db_b.set_arena_judgment_dispatched(judgment_id, "worker-pg", SECOND_TOKEN)
            await db_b.record_output_checker_attempt(
                _record(Verdict.AC), target="arena", owner_id=judgment_id, attempt_token=SECOND_TOKEN
            )

        taking_over = asyncio.create_task(take_over())
        # B's claim waits on A's lock, so it cannot write while A is paused mid-write.
        await asyncio.sleep(0.5)
        assert not taking_over.done()
        paused.resume.set()
        await asyncio.wait_for(asyncio.gather(writing_a, taking_over), timeout=10)

    async with engine.connect() as connection:
        rows = (
            (
                await connection.execute(
                    select(arena_submission_output_checker_attempts.c.checker_verdict).where(
                        arena_submission_output_checker_attempts.c.judgment_id == judgment_id
                    )
                )
            )
            .scalars()
            .all()
        )
    # Only the new owner's attempt survives; the stale one was cleared by it.
    assert rows == ["AC"]
