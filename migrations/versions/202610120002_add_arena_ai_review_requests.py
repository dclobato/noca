"""Add the Arena AI review request table (issue #298).

One row per AI review request freezes the delivery mode, the API key origin and
the credits charged. Recovery, refunds, the admin history and the requeue read
it instead of re-deriving from the user profile. The credit transaction and
batch job tables gain a nullable reference to the request, so rows written
before this revision stay valid and are adopted at run time.

Integrity enforced by the database: at most one ``pending`` request per
submission and at most one ``refund`` transaction per request.

Autovacuum: low-volume table (one insert and a few updates per review request,
no retention loop). No per-table policy is warranted.

Revision ID: 202610120002
Revises: 202610120001
Create Date: 2026-10-12
"""

#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610120002"
down_revision: str | Sequence[str] | None = "202610120001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REQUESTS = "arena_ai_review_requests"
_TX = "arena_ai_credit_transactions"
_BATCH = "arena_ai_batch_jobs"
_FK_TX = "fk_arena_ai_credit_transactions_request_id"
_FK_BATCH = "fk_arena_ai_batch_jobs_request_id"


def upgrade() -> None:
    """Create the request table and the references to it."""
    op.create_table(
        _REQUESTS,
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("submission_id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("key_source", sa.String(length=16), nullable=False),
        sa.Column("origin", sa.String(length=24), server_default="user", nullable=False),
        sa.Column("credits_charged", sa.Integer(), server_default="0", nullable=False),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("failure_reason", sa.String(length=255), nullable=True),
        sa.Column("processing_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("batch_send_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("adopted_legacy", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("mode IN ('batch', 'online')", name="ck_arena_ai_review_requests_mode"),
        sa.CheckConstraint("key_source IN ('platform', 'user')", name="ck_arena_ai_review_requests_key_source"),
        sa.CheckConstraint("origin IN ('user', 'admin_requeue')", name="ck_arena_ai_review_requests_origin"),
        sa.CheckConstraint(
            "status IN ('pending', 'completed', 'failed', 'expired')", name="ck_arena_ai_review_requests_status"
        ),
        sa.CheckConstraint("credits_charged >= 0", name="ck_arena_ai_review_requests_credits_charged"),
        sa.ForeignKeyConstraint(["submission_id"], ["arena_submissions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["arena_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_arena_ai_review_requests_submission_id", _REQUESTS, ["submission_id"])
    op.create_index("ix_arena_ai_review_requests_user_id", _REQUESTS, ["user_id"])
    op.create_index(
        "uq_arena_ai_review_requests_one_pending",
        _REQUESTS,
        ["submission_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )

    with op.batch_alter_table(_TX) as batch_op:
        batch_op.add_column(sa.Column("request_id", sa.String(length=36), nullable=True))
        batch_op.create_foreign_key(_FK_TX, _REQUESTS, ["request_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_arena_ai_credit_transactions_request_id", _TX, ["request_id"])
    op.create_index(
        "uq_arena_ai_credit_transactions_one_refund_per_request",
        _TX,
        ["request_id"],
        unique=True,
        postgresql_where=sa.text("transaction_type = 'refund'"),
        sqlite_where=sa.text("transaction_type = 'refund'"),
    )

    with op.batch_alter_table(_BATCH) as batch_op:
        batch_op.add_column(sa.Column("request_id", sa.String(length=36), nullable=True))
        batch_op.create_foreign_key(_FK_BATCH, _REQUESTS, ["request_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    """Drop the references, then the request table."""
    with op.batch_alter_table(_BATCH) as batch_op:
        batch_op.drop_constraint(_FK_BATCH, type_="foreignkey")
        batch_op.drop_column("request_id")

    op.drop_index("uq_arena_ai_credit_transactions_one_refund_per_request", table_name=_TX)
    op.drop_index("ix_arena_ai_credit_transactions_request_id", table_name=_TX)
    with op.batch_alter_table(_TX) as batch_op:
        batch_op.drop_constraint(_FK_TX, type_="foreignkey")
        batch_op.drop_column("request_id")

    op.drop_index("uq_arena_ai_review_requests_one_pending", table_name=_REQUESTS)
    op.drop_index("ix_arena_ai_review_requests_user_id", table_name=_REQUESTS)
    op.drop_index("ix_arena_ai_review_requests_submission_id", table_name=_REQUESTS)
    op.drop_table(_REQUESTS)
