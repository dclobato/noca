#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest removal deletes the contest event log with the contest (#391)."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import contest_events, submission_judgment_audit
from shared.services.valkey_service import ValkeyRuntime
from tests.web.test_contest_removal_service import (
    CLARIFICATION_ID,
    PROBLEM_ID,
    SUBMISSION_ID,
    TASK_ID,
    USER_ID,
    _seed_complete_graph,
    _SuccessfulRuntime,
)
from web.services.contest_removal_service import remove_inactive_contest


@pytest.mark.asyncio
async def test_removal_deletes_events_their_consequences_and_links(
    session: AsyncSession, stopped_contest, running_contest, uberadmin, tmp_path: Path
) -> None:
    stopped_contest.active = False
    await session.flush()
    await _seed_complete_graph(session, contest_id=stopped_contest.id, uberadmin_id=uberadmin.id)
    base = {"contest_id": stopped_contest.id, "timestamp_seconds": 60, "actor_label": "System"}
    for row in (
        {
            **base,
            "id": "removal-primary",
            "kind": "REJUDGE",
            "visibility": "public",
            "problem_id": PROBLEM_ID,
            "submission_id": SUBMISSION_ID,
            "team_id": USER_ID,
            "task_id": TASK_ID,
            "clarification_id": CLARIFICATION_ID,
            "payload": {"public": {"submission_count": 1}, "staff": {}},
        },
        {
            **base,
            "id": "removal-consequence",
            "kind": "OVERRIDE_SUPERSEDED",
            "visibility": "staff",
            "submission_id": SUBMISSION_ID,
            "caused_by_event_id": "removal-primary",
            "payload": {"public": {}, "staff": {"original_verdict": "WA", "new_verdict": "AC"}},
        },
        {
            **base,
            "id": "kept",
            "contest_id": running_contest.id,
            "kind": "SCOREBOARD_RELEASED",
            "visibility": "public",
            "payload": {"public": {}, "staff": {}},
        },
    ):
        await session.execute(insert(contest_events).values(**row))
    await session.execute(update(submission_judgment_audit).values(contest_event_id="removal-primary"))
    await session.commit()

    statement_dir, testcase_dir = tmp_path / "statements", tmp_path / "testcases"
    statement_dir.mkdir()
    testcase_dir.mkdir()
    await remove_inactive_contest(
        session,
        contest_id=stopped_contest.id,
        actor_uberadmin_id=uberadmin.id,
        valkey_runtime=cast(ValkeyRuntime, _SuccessfulRuntime()),
        statement_dir=statement_dir,
        testcase_dir=testcase_dir,
    )

    remaining = (await session.execute(select(contest_events.c.id))).scalars().all()
    assert remaining == ["kept"]
    assert (await session.execute(select(func.count()).select_from(submission_judgment_audit))).scalar_one() == 0
