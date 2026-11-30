#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Track outstanding rejudges and permit their system announcements."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import sqlalchemy as sa
from alembic import op

revision: str = "202611280007"
down_revision: str | Sequence[str] | None = "202611280006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_CHECK = "ck_contest_events_kind"
_SYSTEM_CHECK = "ck_clarifications_system_announcement"
_SYSTEM_RULE = (
    "team_id IS NOT NULL OR (is_announcement AND is_contest_public AND problem_id IS NOT NULL "
    "AND judge_id IS NULL AND answered_at IS NOT NULL AND answer IS NOT NULL)"
)
_PREVIOUS_KINDS = (
    "REJUDGE",
    "REJUDGE_LIMIT_BATCH",
    "REJUDGE_RECOVERY_BATCH",
    "JUDGING_FIX_STARTED",
    "JUDGING_FIX_COMPLETED",
    "VERDICT_OVERRIDE",
    "OVERRIDE_SUPERSEDED",
    "USER_ADDED",
    "USER_UPDATED",
    "BALLOON_TASK_REMOVED",
    "BALLOON_REVOKED",
    "CONTEST_ENDED_EARLY",
    "CONTEST_STARTED_EARLY",
    "CONTEST_SETTINGS_CHANGED",
    "CHIEF_JUDGE_CHANGED",
    "SCOREBOARD_RELEASED",
    "PROBLEM_SET_RELEASED",
    "PROBLEM_SET_WITHDRAWN",
    "LIMITS_CHANGED",
)
_COMPLETED = "REJUDGE_COMPLETED"


@contextmanager
def _batch_rebuild() -> Iterator[None]:
    """Prevent SQLite's batch table swaps from invoking inbound FK actions."""
    if op.get_context().dialect.name != "sqlite":
        yield
        return

    # The SQLite connection must be physically outside a transaction to
    # turn off FK actions. A savepoint makes all table swaps atomic while
    # the checks are suspended, and we check the links before releasing it.
    conn = op.get_bind()
    enabled = bool(conn.exec_driver_sql("PRAGMA foreign_keys").scalar())
    if enabled:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if conn.exec_driver_sql("PRAGMA foreign_keys").scalar():
            raise RuntimeError("Run this SQLite migration before opening a write transaction.")
    conn.exec_driver_sql("SAVEPOINT rejudge_schema")
    try:
        yield
        if enabled and conn.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RuntimeError("Rejudge migration found an invalid foreign key.")
    except BaseException:
        conn.exec_driver_sql("ROLLBACK TO SAVEPOINT rejudge_schema")
        raise
    finally:
        conn.exec_driver_sql("RELEASE SAVEPOINT rejudge_schema")
        if enabled:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _change_kind_check(kinds: tuple[str, ...]) -> None:
    """Replace the frozen set of database event kinds."""
    with op.batch_alter_table("contest_events") as batch:
        batch.drop_constraint(_KIND_CHECK, type_="check")
        batch.create_check_constraint(_KIND_CHECK, "kind IN (" + ", ".join(map(repr, kinds)) + ")")


def upgrade() -> None:
    """Add durable pending state and allow problem-scoped system announcements."""
    with _batch_rebuild():
        with op.batch_alter_table("clarifications") as batch:
            batch.alter_column("team_id", existing_type=sa.String(36), nullable=True)
            batch.create_check_constraint(_SYSTEM_CHECK, _SYSTEM_RULE)
        _change_kind_check((*_PREVIOUS_KINDS, _COMPLETED))
        op.create_table(
            "pending_rejudges",
            sa.Column(
                "event_id", sa.String(36), sa.ForeignKey("contest_events.id", ondelete="CASCADE"), primary_key=True
            ),
            sa.Column("problem_id", sa.String(36), sa.ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True),
        )
        op.create_index("ix_pending_rejudges_problem_id", "pending_rejudges", ["problem_id"])
        # The reconciler deletes each row after settlement. Vacuum early even
        # when many contests' rejudges are processed in a short window.
        if op.get_context().dialect.name == "postgresql":
            op.execute("ALTER TABLE pending_rejudges SET (autovacuum_vacuum_scale_factor = 0.05)")


def downgrade() -> None:
    """Remove the schema only when all existing history is representable."""
    if any(
        op.get_bind().execute(sa.text(query)).first() is not None
        for query in (
            "SELECT 1 FROM clarifications WHERE team_id IS NULL LIMIT 1",
            "SELECT 1 FROM contest_events WHERE kind = 'REJUDGE_COMPLETED' LIMIT 1",
            "SELECT 1 FROM pending_rejudges LIMIT 1",
        )
    ):
        raise RuntimeError("Downgrade would discard rejudge history or system announcements.")
    with _batch_rebuild():
        op.drop_table("pending_rejudges")
        _change_kind_check(_PREVIOUS_KINDS)
        with op.batch_alter_table("clarifications") as batch:
            batch.drop_constraint(_SYSTEM_CHECK, type_="check")
            batch.alter_column("team_id", existing_type=sa.String(36), nullable=False)
