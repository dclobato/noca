#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.orm import Mapped, relationship

from shared.db_schema import clarification_reads as clarification_reads_table
from shared.db_schema import clarifications as clarifications_table
from web.database import Base

if TYPE_CHECKING:
    from web.models.problem import Problem
    from web.models.users import User


class Clarification(Base):
    __table__ = clarifications_table

    id: Mapped[str]
    team_id: Mapped[str | None]
    judge_id: Mapped[str | None]
    problem_id: Mapped[str | None]
    question: Mapped[str]
    is_contest_public: Mapped[bool]
    is_announcement: Mapped[bool]
    answer: Mapped[str | None]
    created_timestamp_seconds: Mapped[int]
    acquired_at: Mapped[datetime | None]
    acquired_timestamp_seconds: Mapped[int | None]
    answered_at: Mapped[datetime | None]
    answer_read_at: Mapped[datetime | None]
    answered_timestamp_seconds: Mapped[int | None]
    hidden: Mapped[bool]
    hidden_by_judge_id: Mapped[str | None]
    hidden_by_admin_id: Mapped[str | None]
    hidden_at: Mapped[datetime | None]
    hidden_timestamp_seconds: Mapped[int | None]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]

    problem: Mapped[Problem | None] = relationship(
        back_populates="clarifications",
        foreign_keys="[Clarification.problem_id]",
    )
    team: Mapped[User | None] = relationship(
        back_populates="clarifications_as_team",
        foreign_keys="[Clarification.team_id]",
    )
    hidden_by_judge: Mapped[User | None] = relationship(
        back_populates="hidden_clarifications_as_judge",
        foreign_keys="[Clarification.hidden_by_judge_id]",
    )
    hidden_by_admin: Mapped[User | None] = relationship(
        back_populates="hidden_clarifications_as_admin",
        foreign_keys="[Clarification.hidden_by_admin_id]",
    )


class ClarificationRead(Base):
    """One team's read marker for one announcement.

    An announcement is a single row read by many teams, so its read state cannot live in
    the per-row ``Clarification.answer_read_at`` scalar. Absence of a row means unread.
    """

    __table__ = clarification_reads_table

    clarification_id: Mapped[str]
    user_id: Mapped[str]
    read_at: Mapped[datetime]
