#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Batches that recover the Web judgments an operator selected after an infrastructure failure."""

from __future__ import annotations

from sqlalchemy import JSON, CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Table, UniqueConstraint

from ._base import _created_at_column, _id_column, metadata

judgment_recovery_batches = Table(
    "judgment_recovery_batches",
    metadata,
    _id_column(),
    Column("contest_id", String(36), ForeignKey("contests.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("actor_user_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column(
        "actor_uberadmin_id",
        String(36),
        ForeignKey("uber_admins.id", ondelete="SET NULL"),
        nullable=True,
    ),
    Column("selection_mode", String(16), nullable=False, comment="'rows' or 'all_filtered'."),
    Column("filters", JSON, nullable=False, comment="Context only: the stored items define what runs."),
    Column("status", String(16), nullable=False, default="PREPARED", server_default="PREPARED"),
    Column("reason", String(500), nullable=True, comment="Justification, set when the batch is confirmed."),
    Column("selected_count", Integer, nullable=False, default=0, server_default="0"),
    Column("recovered_count", Integer, nullable=False, default=0, server_default="0"),
    Column("skipped_count", Integer, nullable=False, default=0, server_default="0"),
    _created_at_column(),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    CheckConstraint("actor_user_id IS NULL OR actor_uberadmin_id IS NULL", name="ck_judgment_recovery_actor_exclusive"),
    CheckConstraint("selection_mode IN ('rows', 'all_filtered')", name="ck_judgment_recovery_selection_mode"),
    CheckConstraint("status IN ('PREPARED', 'COMPLETED')", name="ck_judgment_recovery_status"),
)

judgment_recovery_batch_items = Table(
    "judgment_recovery_batch_items",
    metadata,
    _id_column(),
    Column(
        "batch_id",
        String(36),
        ForeignKey("judgment_recovery_batches.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("submission_id", String(36), ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False),
    Column("origin_judgment_id", String(36), ForeignKey("submission_judgments.id", ondelete="CASCADE"), nullable=False),
    Column("observed_condition", String(16), nullable=False, comment="'FAILED' or 'HELD' when the batch was prepared."),
    Column("result", String(16), nullable=False, default="PENDING", server_default="PENDING"),
    Column("skip_reason", String(32), nullable=True),
    Column("successor_judgment_id", String(36), ForeignKey("submission_judgments.id", ondelete="SET NULL")),
    UniqueConstraint("batch_id", "submission_id", name="uq_judgment_recovery_item_submission"),
    CheckConstraint("observed_condition IN ('FAILED', 'HELD')", name="ck_judgment_recovery_item_condition"),
    CheckConstraint("result IN ('PENDING', 'RECOVERED', 'SKIPPED')", name="ck_judgment_recovery_item_result"),
)
