#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add the contest event log and link the per-submission audit to it (#391).

``contest_events`` is append-only: one row per unusual change to a contest, at most
tens of rows per contest. It is never updated and no retention or reaper loop prunes
it (rows go only with their contest), so it keeps the default autovacuum settings;
none of the log-table tuning of ``202607180003_tune_autovacuum.py`` applies.

``submission_judgment_audit`` and ``verdict_overrides`` gain a nullable
``contest_event_id``. Existing rows keep NULL: no event can be inferred for them.

The kind, visibility and category lists are frozen here on purpose rather than
imported from application code.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202611280002"
down_revision: str | Sequence[str] | None = "202611280001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "contest_events"
_LINKED = ("submission_judgment_audit", "verdict_overrides")
_KINDS = (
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
_VISIBILITIES = ("public", "staff")
_CATEGORIES = ("test_cases", "validator", "checker_comparator", "limits", "other")


def _in_list(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def upgrade() -> None:
    """Create ``contest_events`` and the nullable audit/override links."""
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("contest_id", sa.String(36), sa.ForeignKey("contests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column(
            "timestamp_seconds", sa.Integer(), nullable=False, comment="Seconds since contest start when it happened."
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("actor_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "actor_uberadmin_id", sa.String(36), sa.ForeignKey("uber_admins.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("actor_label", sa.String(320), nullable=False, comment="Actor label snapshotted at event time."),
        sa.Column("visibility", sa.String(8), nullable=False),
        sa.Column("reason_category", sa.String(24), nullable=True),
        sa.Column("reason", sa.String(1000), nullable=True),
        sa.Column("problem_id", sa.String(36), sa.ForeignKey("problems.id", ondelete="SET NULL"), nullable=True),
        sa.Column("submission_id", sa.String(36), sa.ForeignKey("submissions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("team_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("task_id", sa.String(36), sa.ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "clarification_id", sa.String(36), sa.ForeignKey("clarifications.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column(
            "caused_by_event_id", sa.String(36), sa.ForeignKey(f"{_TABLE}.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("payload", sa.JSON(), nullable=False, server_default="{}"),
        sa.CheckConstraint(_in_list("kind", _KINDS), name="ck_contest_events_kind"),
        sa.CheckConstraint(_in_list("visibility", _VISIBILITIES), name="ck_contest_events_visibility"),
        sa.CheckConstraint(
            "reason_category IS NULL OR " + _in_list("reason_category", _CATEGORIES),
            name="ck_contest_events_reason_category",
        ),
        sa.CheckConstraint("timestamp_seconds >= 0", name="ck_contest_events_timestamp_non_negative"),
        sa.CheckConstraint(
            "actor_user_id IS NULL OR actor_uberadmin_id IS NULL", name="ck_contest_events_actor_exclusive"
        ),
    )
    op.create_index("ix_contest_events_contest_time", _TABLE, ["contest_id", "timestamp_seconds", "created_at"])
    op.create_index("ix_contest_events_contest_kind", _TABLE, ["contest_id", "kind"])
    for column in ("caused_by_event_id", "submission_id", "problem_id"):
        op.create_index(f"ix_contest_events_{column}", _TABLE, [column])

    for table in _LINKED:
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("contest_event_id", sa.String(36), nullable=True))
            batch.create_foreign_key(
                f"fk_{table}_contest_event_id", _TABLE, ["contest_event_id"], ["id"], ondelete="SET NULL"
            )
            batch.create_index(f"ix_{table}_contest_event_id", ["contest_event_id"])


def downgrade() -> None:
    """Drop the links, then the event log."""
    for table in _LINKED:
        with op.batch_alter_table(table) as batch:
            batch.drop_index(f"ix_{table}_contest_event_id")
            batch.drop_constraint(f"fk_{table}_contest_event_id", type_="foreignkey")
            batch.drop_column("contest_event_id")
    for column in ("caused_by_event_id", "submission_id", "problem_id"):
        op.drop_index(f"ix_contest_events_{column}", table_name=_TABLE)
    op.drop_index("ix_contest_events_contest_kind", table_name=_TABLE)
    op.drop_index("ix_contest_events_contest_time", table_name=_TABLE)
    op.drop_table(_TABLE)
