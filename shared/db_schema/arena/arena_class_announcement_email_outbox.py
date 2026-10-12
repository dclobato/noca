#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table definition for the email outbox of class notices (issue #294).

A notice published with the email option writes one row per addressee in the
same transaction as the notice and its recipients. The row is the durable
intention to send: the Arena dispatcher claims it, hands the stored message to
the shared mail queue under a stable ``job_id`` and reconciles the outcome the
mailer records in Valkey. The message is rendered once, at publication, and
every attempt reuses that snapshot.

State machine (terminal states are final)::

    scheduled -> claimed -> enqueued -> delivered | rejected | expired
                                        | exhausted | discarded | lost
    claimed   -> scheduled          (enqueue failed; backoff)
    scheduled | claimed -> dispatch_expired   (recovery window closed)

``recover_until`` is fixed at insertion: the dispatcher never enqueues a row
after it, which is what keeps the deduplication record of the shared queue
(``mail:state:<job_id>``) alive for every enqueue ever made for the row.

Write pattern: rows are inserted in bulk at publication, updated about three
times each (claim, enqueue, outcome) and pruned once their outcome is older
than the deduplication horizon, so dead tuples accumulate like a pruned log.
The migration tightens autovacuum for this table.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Table, Text, func, text

from .._base import _utcnow, metadata

_DISPATCHABLE = text("state IN ('scheduled', 'claimed')")
_ENQUEUED = text("state = 'enqueued'")
_COMPLETED = text("completed_at IS NOT NULL")

arena_class_announcement_email_outbox = Table(
    "arena_class_announcement_email_outbox",
    metadata,
    Column(
        "announcement_id",
        String(36),
        ForeignKey("arena_class_announcements.id", ondelete="CASCADE"),
        primary_key=True,
        comment="FK to the class notice the email announces.",
    ),
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="FK to the addressee; deleting the account removes the row.",
    ),
    Column("job_id", String(128), nullable=False, unique=True, comment="Stable id of the mail-queue job."),
    Column("rate_key", String(64), nullable=False, comment="Mailer sub-limiter key, class:<class id>."),
    Column("to_email", String(320), nullable=False, comment="Address snapshotted at publication."),
    Column("to_name", String(320), nullable=True, comment="Display name snapshotted at publication."),
    Column("subject", String(256), nullable=False, comment="Rendered subject, reused by every attempt."),
    Column("text_body", Text, nullable=False, comment="Rendered plain-text body, reused by every attempt."),
    Column("state", String(24), nullable=False, server_default=text("'scheduled'")),
    Column("attempts", Integer, nullable=False, server_default=text("0"), comment="Enqueue attempts made."),
    Column("last_error", Text, nullable=True, comment="Most recent dispatch or reconciliation error."),
    Column("claimed_by", String(128), nullable=True, comment="Arena worker id holding the claim."),
    Column("claim_token", String(36), nullable=True, comment="Owner token; every claimed write must match it."),
    Column("claim_expires_at", DateTime(timezone=True), nullable=True, comment="End of the claim's lease."),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False, comment="Earliest next enqueue attempt."),
    Column(
        "recover_until",
        DateTime(timezone=True),
        nullable=False,
        comment="Immutable: no enqueue is made after this instant.",
    ),
    Column("created_at", DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False),
    Column("enqueued_at", DateTime(timezone=True), nullable=True, comment="First successful enqueue."),
    Column("last_reconciled_at", DateTime(timezone=True), nullable=True, comment="Last read of the queue state."),
    Column("completed_at", DateTime(timezone=True), nullable=True, comment="When a terminal state was reached."),
    Index(
        "ix_arena_class_notice_email_outbox_dispatch",
        "next_attempt_at",
        postgresql_where=_DISPATCHABLE,
        sqlite_where=_DISPATCHABLE,
    ),
    Index(
        "ix_arena_class_notice_email_outbox_reconcile",
        "last_reconciled_at",
        postgresql_where=_ENQUEUED,
        sqlite_where=_ENQUEUED,
    ),
    Index(
        "ix_arena_class_notice_email_outbox_completed",
        "completed_at",
        postgresql_where=_COMPLETED,
        sqlite_where=_COMPLETED,
    ),
    Index("ix_arena_class_notice_email_outbox_user", "user_id"),
)
