#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""ORM models for failure-recovery batches."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Mapped, relationship

from shared.db_schema import judgment_recovery_batch_items as judgment_recovery_batch_items_table
from shared.db_schema import judgment_recovery_batches as judgment_recovery_batches_table
from web.database import Base
from web.models.submission import Submission, SubmissionJudgment


class JudgmentRecoveryBatch(Base):
    """A fixed set of failed or held judgments an operator prepared for recovery."""

    __table__ = judgment_recovery_batches_table

    id: Mapped[str]
    contest_id: Mapped[str]
    actor_user_id: Mapped[str | None]
    actor_uberadmin_id: Mapped[str | None]
    selection_mode: Mapped[str]
    filters: Mapped[dict[str, Any]]
    status: Mapped[str]
    reason: Mapped[str | None]
    selected_count: Mapped[int]
    recovered_count: Mapped[int]
    skipped_count: Mapped[int]
    created_at: Mapped[datetime]
    completed_at: Mapped[datetime | None]

    items: Mapped[list[JudgmentRecoveryBatchItem]] = relationship(
        back_populates="batch", cascade="all, delete-orphan", order_by="JudgmentRecoveryBatchItem.id"
    )


class JudgmentRecoveryBatchItem(Base):
    """One origin judgment fixed in a batch, with its outcome once confirmed."""

    __table__ = judgment_recovery_batch_items_table

    id: Mapped[str]
    batch_id: Mapped[str]
    submission_id: Mapped[str]
    origin_judgment_id: Mapped[str]
    observed_condition: Mapped[str]
    result: Mapped[str]
    skip_reason: Mapped[str | None]
    successor_judgment_id: Mapped[str | None]

    batch: Mapped[JudgmentRecoveryBatch] = relationship(back_populates="items")
    submission: Mapped[Submission] = relationship()
    origin_judgment: Mapped[SubmissionJudgment] = relationship(
        foreign_keys=[judgment_recovery_batch_items_table.c.origin_judgment_id]
    )
