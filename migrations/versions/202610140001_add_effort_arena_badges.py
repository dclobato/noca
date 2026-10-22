#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add the low- and medium-effort Arena badges to the arenabadge enum.

Only the PostgreSQL enum type needs extending. ``ALTER TYPE ... ADD VALUE``
cannot run inside a transaction block, so it is issued in an autocommit block.
No achievements are backfilled: the first full badge reconciliation after
deployment derives them from history.

Revision ID: 202610140001
Revises: 202610130001
Create Date: 2026-10-14
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "202610140001"
down_revision: str | Sequence[str] | None = "202610130001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_BADGE_VALUES = (
    "earlyriser",
    "syntaxslayer",
    "marathon",
    "strike100",
    "strike365",
    "50problems",
    "250problems",
    "1000problems",
    "neversurrender",
    "polyglot",
    "santashelper",
    "newyearcoder",
    "photofinish",
    "earlybird",
    "hattrick",
    "comeback",
    "flawless",
    "lonewolf",
    "explorer",
    "fullhouse",
)


def upgrade() -> None:
    """Add the new Arena badge values to the arenabadge enum type."""
    if op.get_bind().dialect.name != "postgresql":
        return
    with op.get_context().autocommit_block():
        for value in _NEW_BADGE_VALUES:
            op.execute(f"ALTER TYPE arenabadge ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """No-op.

    PostgreSQL enum values cannot be removed safely without recreating the enum
    and rewriting dependent columns, so the labels are intentionally kept.
    """
