#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real worker commits invalidate complete-history caches, including operational writes."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from autojudge.db import open_db
from autojudge.types import JudgmentOwnershipLost, QueueEntry
from shared.services.contest_report_cache import contest_report_generation_key
from tests.autojudge.test_judge_diagnostics_db import OTHER_TOKEN, TEST_ATTEMPT_TOKEN, _attempt, _judgment
from tests.web.test_contest_report_cache import _FakeValkey
from web.models import Contest, Problem, User


async def test_dispatch_case_retry_hold_and_end_each_rotate(
    engine: AsyncEngine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
) -> None:
    """No scoreboard change is necessary for operational diagnostics to become fresh."""
    judgment_id = await _judgment(session, contest_problem, team_user)
    valkey = _FakeValkey()
    key = contest_report_generation_key(running_contest.id)
    async with open_db(engine, report_valkey=valkey) as db:
        await db.set_judgment_dispatched(judgment_id, "worker", TEST_ATTEMPT_TOKEN)
        previous = valkey.values[key]
        dispatch = await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
        )
        assert valkey.values[key] != previous
        previous = valkey.values[key]
        await db.record_standard_case_attempt(
            _attempt(dispatch), domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN
        )
        assert valkey.values[key] != previous
        previous = valkey.values[key]
        with pytest.raises(JudgmentOwnershipLost):
            await db.record_standard_case_attempt(
                _attempt(dispatch, 2), domain="contest", owner_id=judgment_id, attempt_token=OTHER_TOKEN
            )
        assert valkey.values[key] == previous
        await db.record_operational_failure(
            judgment_id,
            attempt_token=TEST_ATTEMPT_TOKEN,
            reason="sandbox_failure",
            max_requeues=2,
            retry_delay_seconds=1,
        )
        assert valkey.values[key] != previous
        previous = valkey.values[key]
        await db.hold_exhausted_judgment(judgment_id, expected_attempt_token=TEST_ATTEMPT_TOKEN)
        assert valkey.values[key] != previous
        previous = valkey.values[key]
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "error")
        assert valkey.values[key] != previous


@pytest.mark.parametrize("stalled", [False, True])
async def test_cache_failure_cannot_undo_or_stall_a_committed_dispatch(
    engine: AsyncEngine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    stalled: bool,
) -> None:
    """An unavailable or unresponsive cache leaves the committed claim intact."""
    import asyncio
    from unittest.mock import AsyncMock

    from sqlalchemy import select

    from shared.db_schema import submission_judgments
    from shared.enumerations import JudgmentStatus

    judgment_id = await _judgment(session, contest_problem, team_user)
    cache = AsyncMock()
    if stalled:

        async def wait(*args: object, **kwargs: object) -> None:
            """Simulate a cache socket that never answers."""
            await asyncio.Event().wait()

        cache.set.side_effect = wait
    else:
        cache.set.side_effect = OSError("offline")
    async with open_db(engine, report_valkey=cache) as db:
        await asyncio.wait_for(db.set_judgment_dispatched(judgment_id, "worker", TEST_ATTEMPT_TOKEN), timeout=3)
    status = await session.scalar(select(submission_judgments.c.status).where(submission_judgments.c.id == judgment_id))
    assert status == JudgmentStatus.DISPATCHED
