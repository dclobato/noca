#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Best-effort report invalidation after committed Contest worker writes."""

import asyncio
import logging
from contextlib import suppress
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from shared.db_schema import judge_dispatches, problems, submission_judgments, submissions
from shared.services.contest_report_cache import invalidate_contest_report_cache

logger = logging.getLogger(__name__)


async def invalidate_history(
    connection: AsyncConnection,
    valkey: Any,
    *,
    judgment_id: str | None = None,
    dispatch_id: str | None = None,
    attempt_token: str | None = None,
) -> None:
    """Resolve only a Contest owner after commit; never change Arena or test-run caches.

    The lookup runs after the mutation committed and releases its read-only
    transaction. Cache errors must never turn a committed judge write into a
    reported failure or consume another operational attempt. The cache work
    has a fixed one-second budget, independent of judge execution budgets.
    """
    if valkey is None:
        return
    try:
        async with asyncio.timeout(1.0):
            query = (
                select(problems.c.contest_id)
                .join(submissions, submissions.c.problem_id == problems.c.id)
                .join(
                    submission_judgments,
                    submission_judgments.c.submission_id == submissions.c.id,
                )
            )
            if judgment_id is not None:
                query = query.where(submission_judgments.c.id == judgment_id)
            else:
                query = query.join(
                    judge_dispatches, judge_dispatches.c.submission_judgment_id == submission_judgments.c.id
                )
                query = (
                    query.where(judge_dispatches.c.id == dispatch_id)
                    if dispatch_id is not None
                    else query.where(
                        judge_dispatches.c.attempt_token == attempt_token,
                    )
                )
            contest_id = await connection.scalar(query)
            await connection.rollback()
            if contest_id is not None:
                await invalidate_contest_report_cache(valkey, str(contest_id))
    except Exception:
        logger.warning("Could not invalidate committed judging history", exc_info=True)
        with suppress(Exception):
            await connection.rollback()
