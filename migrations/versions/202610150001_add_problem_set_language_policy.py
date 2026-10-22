"""Add the per-problem-set language policy (issue #316).

``arena_problem_sets.language_mode`` is ``ALL`` or ``SELECTED``. Its server
default ``ALL`` gives every existing set the unrestricted policy; the current
catalog is deliberately not materialised as a selection, so ``ALL`` keeps
following languages activated later. ``arena_problem_set_languages`` holds the
selection of ``SELECTED`` sets.

Autovacuum: the selection table is low-churn teacher configuration with no
retention or reaper loop, so it keeps the default autovacuum settings.

Revision ID: 202610150001
Revises: 202610140001
Create Date: 2026-10-15
"""

#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610150001"
down_revision: str | Sequence[str] | None = "202610140001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SETS = "arena_problem_sets"
_SELECTION = "arena_problem_set_languages"
_CONSTRAINT = "ck_arena_problem_sets_language_mode"


def upgrade() -> None:
    """Add the language mode to problem sets and create the selection table."""
    with op.batch_alter_table(_SETS) as batch_op:
        batch_op.add_column(
            sa.Column(
                "language_mode",
                sa.String(length=16),
                nullable=False,
                server_default=sa.text("'ALL'"),
                comment="ALL accepts every active language; SELECTED only those in arena_problem_set_languages.",
            )
        )
        batch_op.create_check_constraint(_CONSTRAINT, "language_mode IN ('ALL', 'SELECTED')")
    op.create_table(
        _SELECTION,
        sa.Column(
            "problem_set_id",
            sa.String(length=36),
            sa.ForeignKey("arena_problem_sets.id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to arena_problem_sets.",
        ),
        sa.Column(
            "language_id",
            sa.String(length=64),
            sa.ForeignKey("languages.id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to languages; one of the languages a SELECTED-mode set accepts.",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_arena_problem_set_languages_language", _SELECTION, ["language_id"])


def downgrade() -> None:
    """Drop the selection table and the language mode."""
    op.drop_index("ix_arena_problem_set_languages_language", table_name=_SELECTION)
    op.drop_table(_SELECTION)
    with op.batch_alter_table(_SETS) as batch_op:
        batch_op.drop_constraint(_CONSTRAINT, type_="check")
        batch_op.drop_column("language_mode")
