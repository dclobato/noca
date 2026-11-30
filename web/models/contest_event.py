#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""ORM mapping of the contest event log (#391).

Rows are written only through :mod:`web.services.contest_event_service`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Mapped

from shared.db_schema import contest_events as contest_events_table
from web.database import Base


class ContestEvent(Base):
    """One unusual change to a contest, as recorded when it happened."""

    __table__ = contest_events_table

    id: Mapped[str]
    contest_id: Mapped[str]
    kind: Mapped[str]
    timestamp_seconds: Mapped[int]
    created_at: Mapped[datetime]
    actor_user_id: Mapped[str | None]
    actor_uberadmin_id: Mapped[str | None]
    actor_label: Mapped[str]
    visibility: Mapped[str]
    reason_category: Mapped[str | None]
    reason: Mapped[str | None]
    problem_id: Mapped[str | None]
    submission_id: Mapped[str | None]
    team_id: Mapped[str | None]
    task_id: Mapped[str | None]
    clarification_id: Mapped[str | None]
    caused_by_event_id: Mapped[str | None]
    payload: Mapped[dict[str, Any]]
