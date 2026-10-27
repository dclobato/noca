"""Add the durable progress of a paged full badge pass (issue #323).

The full badge reconciliation commits one page of users at a time. Its progress
lives in nullable ``pass_*`` columns of the existing singleton
``arena_badge_cycle_state``, all ``NULL`` while no pass is pending: the pass
identity, its logical instant and start, the rule version it was created with,
the cursor (the last user id whose page committed), and running counts.

Autovacuum: the table holds one row, updated once per committed page and at the
start and end of a pass. That is low churn, so it keeps the default autovacuum
settings. The pass's staged inputs are session temporary tables, not schema.

Revision ID: 202610230001
Revises: 202610150001
Create Date: 2026-10-23
"""

#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610230001"
down_revision: str | Sequence[str] | None = "202610150001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "arena_badge_cycle_state"

# Frozen here rather than imported, so later schema edits never change this migration.
_COLUMNS: tuple[tuple[str, sa.types.TypeEngine[object], str], ...] = (
    ("pass_id", sa.String(length=36), "Identity of the pending full pass; NULL when none."),
    (
        "pass_now",
        sa.DateTime(timezone=True),
        "Logical instant of the pending pass, reused by every page and on resume.",
    ),
    (
        "pass_started_at",
        sa.DateTime(timezone=True),
        "When the pending pass began; the watermark never passes it on completion.",
    ),
    (
        "pass_rules_version",
        sa.Integer(),
        "BADGE_RULES_VERSION the pending pass was created with; another version abandons it.",
    ),
    ("pass_cursor", sa.String(length=36), "Last user id whose page committed; NULL until the first page commits."),
    ("pass_batches", sa.Integer(), "Pages committed by the pending pass."),
    ("pass_inserted", sa.Integer(), "Badges inserted by the pending pass so far."),
    ("pass_reanchored", sa.Integer(), "Badges re-anchored by the pending pass so far."),
    ("pass_revoked", sa.Integer(), "Badges revoked by the pending pass so far."),
    ("pass_notified", sa.Integer(), "Users notified by the pending pass so far."),
    ("pass_attempts", sa.Integer(), "Starts and resumes of the pending pass."),
)


def upgrade() -> None:
    """Add the nullable progress columns; no pass is pending afterwards."""
    with op.batch_alter_table(_TABLE) as batch_op:
        for name, type_, comment in _COLUMNS:
            batch_op.add_column(sa.Column(name, type_, nullable=True, comment=comment))


def downgrade() -> None:
    """Drop the progress columns, abandoning any pending pass."""
    with op.batch_alter_table(_TABLE) as batch_op:
        for name, _, _ in reversed(_COLUMNS):
            batch_op.drop_column(name)
