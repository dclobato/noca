#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add the per-class notice board: notices and their materialized recipients.

``arena_class_announcements`` holds the permanent notices of a class and
``arena_class_announcement_recipients`` one row per (notice, user). Class
notices never share the platform ``announcements`` table. No backfill: no class
has a notice before this revision, so existing memberships owe no recipient row.

Autovacuum: notices are insert-only and few. Recipient rows are inserted in bulk
at publication and enrolment, updated at most twice in their life (first view,
acknowledgment) and never pruned, so neither table is high-churn and both keep
the server-wide defaults.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610110003"
down_revision: str | Sequence[str] | None = "202610110002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PENDING = sa.text("required AND acknowledged_at IS NULL")


def upgrade() -> None:
    """Create the notice and recipient tables with their indexes."""
    op.create_table(
        "arena_class_announcements",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "class_id",
            sa.String(length=36),
            sa.ForeignKey("arena_classes.id", ondelete="CASCADE"),
            nullable=False,
            comment="FK to arena_classes; a notice belongs to exactly one class.",
        ),
        sa.Column("title", sa.String(length=256), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, comment="Markdown source (LaTeX and Mermaid allowed)."),
        sa.Column(
            "required",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment="Recipients must acknowledge the notice explicitly.",
        ),
        sa.Column(
            "email_requested",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment="The publisher asked for the notice to be emailed to the active members.",
        ),
        sa.Column(
            "published_by_id",
            sa.String(length=36),
            nullable=False,
            comment="Opaque arena_users id of the publisher; no FK on purpose, the notice outlives the account.",
        ),
        sa.Column(
            "published_by_label",
            sa.String(length=320),
            nullable=False,
            comment="Display name of the publisher, snapshotted at publish time.",
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_arena_class_announcements_class_published",
        "arena_class_announcements",
        ["class_id", sa.text("published_at DESC"), sa.text("id DESC")],
    )
    op.create_table(
        "arena_class_announcement_recipients",
        sa.Column(
            "announcement_id",
            sa.String(length=36),
            sa.ForeignKey("arena_class_announcements.id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to the class notice.",
        ),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("arena_users.id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to the Arena user the notice is addressed to.",
        ),
        sa.Column(
            "required",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment="Copy of the immutable notice flag, so pending lookups need no join.",
        ),
        sa.Column(
            "added_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
            comment="When the user became a recipient: at publication or at enrolment.",
        ),
        sa.Column(
            "first_viewed_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="First time the notice body was shown to the user; never overwritten.",
        ),
        sa.Column(
            "acknowledged_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the user explicitly acknowledged a compulsory notice; never overwritten.",
        ),
    )
    op.create_index(
        "ix_arena_class_announcement_recipients_user",
        "arena_class_announcement_recipients",
        ["user_id"],
    )
    op.create_index(
        "ix_arena_class_announcement_recipients_pending",
        "arena_class_announcement_recipients",
        ["user_id"],
        postgresql_where=_PENDING,
        sqlite_where=_PENDING,
    )


def downgrade() -> None:
    """Drop the recipient and notice tables."""
    op.drop_index(
        "ix_arena_class_announcement_recipients_pending",
        table_name="arena_class_announcement_recipients",
    )
    op.drop_index(
        "ix_arena_class_announcement_recipients_user",
        table_name="arena_class_announcement_recipients",
    )
    op.drop_table("arena_class_announcement_recipients")
    op.drop_index("ix_arena_class_announcements_class_published", table_name="arena_class_announcements")
    op.drop_table("arena_class_announcements")
