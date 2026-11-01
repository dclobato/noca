#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Durable, attempt-owned progress checkpoints for Contest judgments."""

from datetime import datetime

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from autojudge.db._base import JUDGMENT_DISPATCHABLE_STATUSES, AttemptClaim, _DatabaseBase
from autojudge.types import JudgmentOwnershipLost
from shared.db_schema import submission_judgments


def progress_clock(connection: AsyncConnection) -> ColumnElement[datetime]:
    """Return database wall time, including time spent waiting for a row lock."""
    return func.clock_timestamp() if connection.dialect.name == "postgresql" else func.current_timestamp()


class _JudgmentProgressMixin(_DatabaseBase):
    """Persist progress under the same row lock used by recovery decisions."""

    async def refresh_judgment_progress(self, judgment_id: str, attempt_token: str) -> None:
        """Commit a checkpoint only while this live, unheld attempt owns the judgment.

        A checkpoint and a stale hold serialize on the judgment row. The winner
        either refreshes the deadline the recovery reader sees, or revokes the
        token so this attempt stops. No heartbeat extends a stalled execution.

        Args:
            judgment_id: Judgment making compilation or case progress.
            attempt_token: Token of the attempt reporting progress.

        Raises:
            JudgmentOwnershipLost: If this attempt is no longer live and owned.
        """
        claim = AttemptClaim(submission_judgments, judgment_id, attempt_token)
        owned = await self._conn.scalar(
            select(submission_judgments.c.id)
            .where(
                self._claim_predicate(claim),
                submission_judgments.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
                submission_judgments.c.held_at.is_(None),
            )
            .with_for_update()
        )
        if owned is None:
            await self._conn.rollback()
            raise JudgmentOwnershipLost(f"Judgment {judgment_id} cannot report progress for this attempt")
        await self._conn.execute(
            update(submission_judgments)
            .where(self._claim_predicate(claim))
            .values(last_progress_at=progress_clock(self._conn))
        )
        await self._conn.commit()
