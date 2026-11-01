#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Read recorded dispatches and only their last case, in two contest-scoped queries."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import judge_case_attempts as cases
from shared.db_schema import judge_dispatches as dispatches
from shared.db_schema import problems, submission_judgments, submissions, users


async def load_contest_history_dispatches(session: AsyncSession, contest_id: str) -> dict[str, list[dict[str, Any]]]:
    """Return recorded attempts without copying a judgment's aggregate result onto them.

    Last-case selection is deterministic and happens in SQL, so this reader
    never materializes all test cases and never queries once per dispatch.
    """
    scope = (
        select(submission_judgments.c.id)
        .join(submissions, submissions.c.id == submission_judgments.c.submission_id)
        .join(problems, problems.c.id == submissions.c.problem_id)
        .join(users, users.c.id == submissions.c.team_id)
        .where(problems.c.contest_id == contest_id, users.c.contest_id == contest_id)
    )
    statement = select(dispatches).where(dispatches.c.submission_judgment_id.in_(scope))
    rows = (await session.execute(statement.order_by(dispatches.c.dispatched_at, dispatches.c.id))).mappings().all()
    ranked = (
        select(
            cases.c.dispatch_id,
            cases.c.test_case_ordinal,
            cases.c.attempt_number,
            cases.c.verdict,
            cases.c.failure_reason,
            cases.c.crash_reason,
            func.row_number()
            .over(
                partition_by=cases.c.dispatch_id,
                order_by=(
                    cases.c.finished_at.desc(),
                    cases.c.started_at.desc(),
                    cases.c.test_case_ordinal.desc(),
                    cases.c.attempt_number.desc(),
                    cases.c.id.desc(),
                ),
            )
            .label("position"),
        )
        .join(dispatches, cases.c.dispatch_id == dispatches.c.id)
        .where(
            dispatches.c.submission_judgment_id.in_(scope),
        )
        .subquery()
    )
    last_cases = {
        row.dispatch_id: dict(row._mapping)
        for row in await session.execute(select(ranked).where(ranked.c.position == 1))
    }
    result: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        result[row["submission_judgment_id"]].append({**row, "last_case": last_cases.get(row["id"])})
    return dict(result)
