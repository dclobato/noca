#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Link a retrieval to its balloon delivery and audit delivery adjustments."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202611300001"
down_revision: str | Sequence[str] | None = "202611280007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_CHECK = "ck_contest_events_kind"
_ADJUSTED = "BALLOON_TASK_ADJUSTED"
_PREVIOUS_KINDS = (
    "REJUDGE",
    "REJUDGE_COMPLETED",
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


def _replace_kind_check(kinds: tuple[str, ...]) -> None:
    """Replace the event whitelist without invoking inbound SQLite FK actions."""
    conn = op.get_bind()
    sqlite = conn.dialect.name == "sqlite"
    enabled = sqlite and bool(conn.exec_driver_sql("PRAGMA foreign_keys").scalar())
    if enabled:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if conn.exec_driver_sql("PRAGMA foreign_keys").scalar():
            raise RuntimeError("Run this SQLite migration before opening a write transaction.")
    if sqlite:
        conn.exec_driver_sql("SAVEPOINT balloon_event_schema")
    try:
        with op.batch_alter_table("contest_events") as batch:
            batch.drop_constraint(_KIND_CHECK, type_="check")
            batch.create_check_constraint(_KIND_CHECK, "kind IN (" + ", ".join(map(repr, kinds)) + ")")
        if enabled and conn.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RuntimeError("Balloon migration found an invalid foreign key.")
    except BaseException:
        if sqlite:
            conn.exec_driver_sql("ROLLBACK TO SAVEPOINT balloon_event_schema")
        raise
    finally:
        if sqlite:
            conn.exec_driver_sql("RELEASE SAVEPOINT balloon_event_schema")
        if enabled:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _label_historical_events() -> None:
    """Store the original balloon type on legacy staff events when it is recoverable."""
    events = sa.table(
        "contest_events", sa.column("id"), sa.column("kind"), sa.column("task_id"), sa.column("payload", sa.JSON)
    )
    tasks = sa.table("tasks", sa.column("id"), sa.column("type"), sa.column("retrieval_delivery_id"))
    delivery = tasks.alias("delivery")
    connection = op.get_bind()
    rows = connection.execute(
        sa.select(events.c.id, events.c.payload, delivery.c.type)
        .join(tasks, tasks.c.id == events.c.task_id)
        .join(delivery, delivery.c.id == tasks.c.retrieval_delivery_id)
        .where(events.c.kind == "BALLOON_REVOKED")
    ).all()
    for event_id, payload, balloon_type in rows:
        if not isinstance(payload, dict) or not isinstance(payload.get("staff"), dict):
            continue
        task = payload["staff"].get("task")
        if isinstance(task, dict) and not task.get("balloon_type"):
            task["balloon_type"] = balloon_type
            connection.execute(events.update().where(events.c.id == event_id).values(payload=payload))


def upgrade() -> None:
    """Persist the delivery reference and recover historical links when possible."""
    _replace_kind_check((*_PREVIOUS_KINDS, _ADJUSTED))
    op.execute("ALTER TABLE tasks ADD COLUMN retrieval_delivery_id VARCHAR(36) REFERENCES tasks(id) ON DELETE SET NULL")
    # Earlier revisions can add the enum value in this same PostgreSQL transaction.
    op.execute(
        """
        UPDATE tasks AS retrieval
        SET retrieval_delivery_id = (
            SELECT delivery.id FROM tasks AS delivery
            WHERE delivery.problem_id = retrieval.problem_id
              AND delivery.team_id = retrieval.team_id
              AND delivery.type IN ('FIRST_BALLOON', 'BALLOON')
              AND delivery.balloon_revoked
              AND delivery.created_at <= retrieval.created_at
            ORDER BY delivery.created_at DESC, delivery.id
            LIMIT 1
        )
        WHERE CAST(retrieval.type AS VARCHAR) = 'REVOKE_BALLOON'
        """
    )

    op.create_index("ix_tasks_retrieval_delivery_id", "tasks", ["retrieval_delivery_id"])
    _label_historical_events()


def downgrade() -> None:
    """Downgrade only if the earlier schema can still represent the history."""
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT id FROM contest_events WHERE kind = 'BALLOON_TASK_ADJUSTED' "
                "UNION ALL SELECT id FROM tasks WHERE retrieval_delivery_id IS NOT NULL LIMIT 1"
            )
        )
        .first()
        is not None
    ):
        raise RuntimeError("Downgrade would discard balloon reconciliation history.")
    _replace_kind_check(_PREVIOUS_KINDS)
    op.drop_index("ix_tasks_retrieval_delivery_id", table_name="tasks")
    op.execute("ALTER TABLE tasks DROP COLUMN retrieval_delivery_id")
