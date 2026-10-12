"""Add the email outbox of class notices.

``arena_class_announcement_email_outbox`` holds one row per (notice, addressee)
for a notice published with the email option: the rendered message, a stable
mail-queue job id and the dispatch state. Rows are written in the publication
transaction and settled by the Arena dispatcher (issue #294).

Autovacuum: rows are inserted in bulk, updated about three times each (claim,
enqueue, outcome) and pruned once their outcome is older than the deduplication
horizon, which is the profile of a pruned log. The table gets the same storage
parameters as the other pruned logs (``202607180003``). The settings only exist
on PostgreSQL; other dialects skip them.

Revision ID: 202610110004
Revises: 202610110003
Create Date: 2026-10-11 21:50:00.000000
"""

#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610110004"
down_revision: str | Sequence[str] | None = "202610110003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "arena_class_announcement_email_outbox"
_DISPATCHABLE = sa.text("state IN ('scheduled', 'claimed')")
_ENQUEUED = sa.text("state = 'enqueued'")
_COMPLETED = sa.text("completed_at IS NOT NULL")
_AUTOVACUUM = {
    "autovacuum_vacuum_scale_factor": "0.05",
    "autovacuum_vacuum_threshold": "100",
    "autovacuum_vacuum_insert_scale_factor": "0.05",
    "autovacuum_analyze_scale_factor": "0.05",
    "autovacuum_analyze_threshold": "100",
}


def upgrade() -> None:
    """Create the outbox table, its indexes and (PostgreSQL) its autovacuum settings."""
    op.create_table(
        _TABLE,
        sa.Column(
            "announcement_id",
            sa.String(length=36),
            sa.ForeignKey("arena_class_announcements.id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to the class notice the email announces.",
        ),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("arena_users.id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to the addressee; deleting the account removes the row.",
        ),
        sa.Column(
            "job_id", sa.String(length=128), nullable=False, unique=True, comment="Stable id of the mail-queue job."
        ),
        sa.Column(
            "rate_key", sa.String(length=64), nullable=False, comment="Mailer sub-limiter key, class:<class id>."
        ),
        sa.Column("to_email", sa.String(length=320), nullable=False, comment="Address snapshotted at publication."),
        sa.Column("to_name", sa.String(length=320), nullable=True, comment="Display name snapshotted at publication."),
        sa.Column(
            "subject", sa.String(length=256), nullable=False, comment="Rendered subject, reused by every attempt."
        ),
        sa.Column("text_body", sa.Text(), nullable=False, comment="Rendered plain-text body, reused by every attempt."),
        sa.Column("state", sa.String(length=24), server_default=sa.text("'scheduled'"), nullable=False),
        sa.Column(
            "attempts", sa.Integer(), server_default=sa.text("0"), nullable=False, comment="Enqueue attempts made."
        ),
        sa.Column("last_error", sa.Text(), nullable=True, comment="Most recent dispatch or reconciliation error."),
        sa.Column("claimed_by", sa.String(length=128), nullable=True, comment="Arena worker id holding the claim."),
        sa.Column(
            "claim_token",
            sa.String(length=36),
            nullable=True,
            comment="Owner token; every claimed write must match it.",
        ),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True, comment="End of the claim's lease."),
        sa.Column(
            "next_attempt_at", sa.DateTime(timezone=True), nullable=False, comment="Earliest next enqueue attempt."
        ),
        sa.Column(
            "recover_until",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="Immutable: no enqueue is made after this instant.",
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=True, comment="First successful enqueue."),
        sa.Column(
            "last_reconciled_at", sa.DateTime(timezone=True), nullable=True, comment="Last read of the queue state."
        ),
        sa.Column(
            "completed_at", sa.DateTime(timezone=True), nullable=True, comment="When a terminal state was reached."
        ),
    )
    op.create_index(
        "ix_arena_class_notice_email_outbox_dispatch",
        _TABLE,
        ["next_attempt_at"],
        postgresql_where=_DISPATCHABLE,
        sqlite_where=_DISPATCHABLE,
    )
    op.create_index(
        "ix_arena_class_notice_email_outbox_reconcile",
        _TABLE,
        ["last_reconciled_at"],
        postgresql_where=_ENQUEUED,
        sqlite_where=_ENQUEUED,
    )
    op.create_index(
        "ix_arena_class_notice_email_outbox_completed",
        _TABLE,
        ["completed_at"],
        postgresql_where=_COMPLETED,
        sqlite_where=_COMPLETED,
    )
    op.create_index("ix_arena_class_notice_email_outbox_user", _TABLE, ["user_id"])
    if op.get_bind().dialect.name == "postgresql":
        params = ", ".join(f"{key} = {value}" for key, value in _AUTOVACUUM.items())
        op.execute(f"ALTER TABLE {_TABLE} SET ({params})")


def downgrade() -> None:
    """Drop the outbox table and its indexes."""
    op.drop_index("ix_arena_class_notice_email_outbox_user", table_name=_TABLE)
    op.drop_index("ix_arena_class_notice_email_outbox_completed", table_name=_TABLE)
    op.drop_index("ix_arena_class_notice_email_outbox_reconcile", table_name=_TABLE)
    op.drop_index("ix_arena_class_notice_email_outbox_dispatch", table_name=_TABLE)
    op.drop_table(_TABLE)
