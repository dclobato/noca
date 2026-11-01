#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Invalidate report generations after Web history and identity transactions commit."""

from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from shared.services.contest_report_cache import invalidate_contest_report_cache
from web.models.contest import Contest

_HISTORY_TABLES = {
    "contests",
    "users",
    "uber_admins",
    "problems",
    "languages",
    "submissions",
    "submission_judgments",
    "submission_judgment_audit",
    "verdict_overrides",
    "human_submission_confirmations",
    "problem_limit_change_batches",
    "problem_limit_change_batch_submissions",
    "judgment_recovery_batches",
    "judgment_recovery_batch_items",
}


@event.listens_for(Session, "after_flush")
def _track_history_flush(session: Session, context: Any) -> None:
    """Remember relevant ORM writes until their transaction commits or rolls back."""
    if "history_valkey" in session.info and any(
        getattr(getattr(item, "__table__", None), "name", None) in _HISTORY_TABLES
        for item in session.new.union(session.dirty).union(session.deleted)
    ):
        session.info["history_changed"] = True


@event.listens_for(Session, "do_orm_execute")
def _track_history_statement(state: ORMExecuteState) -> None:
    """Include Core/bulk statements issued through the Web session."""
    if (
        (state.is_insert or state.is_update or state.is_delete)
        and "history_valkey" in state.session.info
        and getattr(getattr(state.statement, "table", None), "name", None) in _HISTORY_TABLES
    ):
        state.session.info["history_changed"] = True


@event.listens_for(Session, "after_soft_rollback")
def _forget_history_rollback(session: Session, previous: Any) -> None:
    """Discard invalidation only when the whole transaction was rolled back."""
    if previous.parent is None:
        session.info.pop("history_changed", None)


class HistoryCacheSession(AsyncSession):
    """Await invalidation after successful commits, including service-owned commits."""

    async def commit(self) -> None:
        """Capture contest scope before commit, then rotate generations after durability."""
        await self.flush()
        contest_ids = []
        if self.info.get("history_changed"):
            scope = select(Contest.id)
            if slug := self.info.get("history_slug"):
                scope = scope.where(Contest.login_slug == slug)
            # Global identity changes can affect historical actors in any contest.
            contest_ids = list(await self.scalars(scope))
        await super().commit()
        self.info.pop("history_changed", None)
        for contest_id in contest_ids:
            await invalidate_contest_report_cache(self.info.get("history_valkey"), str(contest_id))
