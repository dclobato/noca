#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tighten autovacuum on the judge diagnostics history tables (#358).

``202610260001`` kept the server defaults because both tables lived as long as
their owner. The retention loop now deletes whole owners' histories in
batches, so both tables become append-mostly logs pruned in bulk (dispatch
rows also take an update when their case loop starts and one when they close).
They receive the log-table settings of ``202607180003_tune_autovacuum.py``: a
lower vacuum scale factor for the dead tuples each pruning batch leaves, and a
lower insert-driven trigger so visibility maps and freezing keep up with the
case rows each judgment appends. Other dialects have no storage parameters.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "202611070001"
down_revision: str | Sequence[str] | None = "202610300002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("judge_dispatches", "judge_case_attempts")
SETTINGS = {
    "autovacuum_vacuum_scale_factor": "0.05",
    "autovacuum_vacuum_threshold": "100",
    "autovacuum_vacuum_insert_scale_factor": "0.05",
    "autovacuum_analyze_scale_factor": "0.05",
    "autovacuum_analyze_threshold": "100",
}


def upgrade() -> None:
    """Apply the log-table autovacuum settings to both history tables (PostgreSQL)."""
    if op.get_bind().dialect.name != "postgresql":
        return
    params = ", ".join(f"{key} = {value}" for key, value in SETTINGS.items())
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} SET ({params})")


def downgrade() -> None:
    """Reset both history tables to the server-wide autovacuum defaults (PostgreSQL)."""
    if op.get_bind().dialect.name != "postgresql":
        return
    keys = ", ".join(sorted(SETTINGS))
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} RESET ({keys})")
