#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Record when the task reaper, not a handler, closed a task (#360).

``tasks.auto_concluded`` marks tasks the reaper finished after the contest
ended on behalf of the contest owner. Existing rows are backfilled from the
reaper's footprint: a handler can only finish a task while the contest runs and
after acquiring it, whereas the reaper closes it after the end and clears
``acquired_at``.

Write pattern: one extra column on an existing low-churn table; default
autovacuum remains suitable.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "202610280001"
down_revision: str = "202610260001"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Add ``tasks.auto_concluded`` and backfill reaper-closed tasks."""
    op.add_column(
        "tasks",
        sa.Column(
            "auto_concluded",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="True when the task reaper closed the task after the contest ended, on behalf of the contest "
            "owner, rather than a handler finishing it.",
        ),
    )
    op.execute(
        """
        UPDATE tasks AS t
           SET auto_concluded = true
          FROM users AS u
          JOIN contests AS c ON c.id = u.contest_id
         WHERE u.id = t.team_id
           AND t.finished_at IS NOT NULL
           AND t.acquired_at IS NULL
           AND t.finished_at > c.start_time + make_interval(mins => c.duration_minutes)
        """
    )


def downgrade() -> None:
    """Drop ``tasks.auto_concluded``."""
    op.drop_column("tasks", "auto_concluded")
