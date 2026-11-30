#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table of the contest event log (#391).

Append-only at runtime: the Web contest event service and the shared balloon
reconciler insert rows. Contest removal deletes them with the contest.
Low churn (tens of rows per contest) and no retention loop mean the
table keeps the default autovacuum settings.
"""

from __future__ import annotations

from sqlalchemy import JSON, CheckConstraint, Column, ForeignKey, Index, Integer, String, Table

from shared.contest_events import MAX_REASON_CHARS, ContestEventKind, ContestEventReasonCategory, ContestEventVisibility

from ._base import _created_at_column, _id_column, metadata


def _in_list(column: str, values: list[str]) -> str:
    quoted = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({quoted})"


KIND_VALUES = [kind.value for kind in ContestEventKind]
VISIBILITY_VALUES = [visibility.value for visibility in ContestEventVisibility]
REASON_CATEGORY_VALUES = [category.value for category in ContestEventReasonCategory]

contest_events = Table(
    "contest_events",
    metadata,
    _id_column(),
    Column("contest_id", String(36), ForeignKey("contests.id", ondelete="CASCADE"), nullable=False),
    Column("kind", String(40), nullable=False),
    Column(
        "timestamp_seconds",
        Integer,
        nullable=False,
        comment="Seconds since contest start when the event happened.",
    ),
    _created_at_column(),
    Column("actor_user_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column("actor_uberadmin_id", String(36), ForeignKey("uber_admins.id", ondelete="SET NULL"), nullable=True),
    Column(
        "actor_label",
        String(320),
        nullable=False,
        comment="Actor's display label snapshotted at event time; 'System' when there is no actor.",
    ),
    Column("visibility", String(8), nullable=False),
    Column("reason_category", String(24), nullable=True),
    Column("reason", String(MAX_REASON_CHARS), nullable=True),
    Column("problem_id", String(36), ForeignKey("problems.id", ondelete="SET NULL"), nullable=True),
    Column("submission_id", String(36), ForeignKey("submissions.id", ondelete="SET NULL"), nullable=True),
    Column("team_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column("task_id", String(36), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
    Column("clarification_id", String(36), ForeignKey("clarifications.id", ondelete="SET NULL"), nullable=True),
    Column(
        "caused_by_event_id",
        String(36),
        ForeignKey("contest_events.id", ondelete="SET NULL"),
        nullable=True,
        comment="Primary event a consequence event (such as an override superseded by a rejudge) follows from.",
    ),
    Column(
        "payload",
        JSON,
        nullable=False,
        server_default="{}",
        comment='Kind-specific {"public": ..., "staff": ...}; see shared.contest_event_payloads.',
    ),
    CheckConstraint(_in_list("kind", KIND_VALUES), name="ck_contest_events_kind"),
    CheckConstraint(_in_list("visibility", VISIBILITY_VALUES), name="ck_contest_events_visibility"),
    CheckConstraint(
        "reason_category IS NULL OR " + _in_list("reason_category", REASON_CATEGORY_VALUES),
        name="ck_contest_events_reason_category",
    ),
    CheckConstraint("timestamp_seconds >= 0", name="ck_contest_events_timestamp_non_negative"),
    CheckConstraint(
        "actor_user_id IS NULL OR actor_uberadmin_id IS NULL",
        name="ck_contest_events_actor_exclusive",
    ),
)

Index(
    "ix_contest_events_contest_time",
    contest_events.c.contest_id,
    contest_events.c.timestamp_seconds,
    contest_events.c.created_at,
)
Index("ix_contest_events_contest_kind", contest_events.c.contest_id, contest_events.c.kind)
Index("ix_contest_events_caused_by_event_id", contest_events.c.caused_by_event_id)
Index("ix_contest_events_submission_id", contest_events.c.submission_id)
Index("ix_contest_events_problem_id", contest_events.c.problem_id)
