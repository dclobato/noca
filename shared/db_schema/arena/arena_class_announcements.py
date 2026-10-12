#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table definitions for the per-class notice board of the Arena.

A class notice is private to one class and deliberately lives apart from the
platform ``announcements`` table: everything that reads that table filters by
publishing surface only, so a class notice stored there would reach the global
board and every user's mandatory-acknowledgment queue.

A published notice is permanent. Nothing updates or deletes a row of
``arena_class_announcements``; a mistake is corrected by publishing another
notice. The publisher is recorded like the platform board records it: an opaque
``published_by_id`` with no foreign key plus a ``published_by_label`` snapshot,
so the notice outlives the account that wrote it.

``arena_class_announcement_recipients`` materializes who a notice is addressed
to. A row is written when the notice is published (every active member at that
moment) and when a user is enrolled (every earlier notice of the class), and is
never removed when the membership is: what a student has seen or acknowledged,
and what a removed student still has to acknowledge, cannot be rebuilt from the
dated membership history, which keeps only the last status of each day.

``required`` is copied from the notice into each recipient row. The notice is
immutable, so the copy cannot drift, and it lets the "does this user have an
unacknowledged compulsory notice" probe be answered by an index on the user
alone, without joining the notices of every class the user ever belonged to.

Write pattern: notices are insert-only and few. Recipient rows are inserted in
bulk at publication and enrolment, updated at most twice in their whole life
(first view, acknowledgment) and never pruned, so dead tuples stay bounded by
twice the row count spread over months. Both tables keep the server-wide
autovacuum defaults; no per-table tuning migration is needed.
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, String, Table, Text, func, text

from .._base import _id_column, _utcnow, metadata

arena_class_announcements = Table(
    "arena_class_announcements",
    metadata,
    _id_column(),
    Column(
        "class_id",
        String(36),
        ForeignKey("arena_classes.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK to arena_classes; a notice belongs to exactly one class.",
    ),
    Column("title", String(256), nullable=False),
    Column("body", Text, nullable=False, comment="Markdown source (LaTeX and Mermaid allowed)."),
    Column(
        "required",
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="Recipients must acknowledge the notice explicitly.",
    ),
    Column(
        "email_requested",
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="The publisher asked for the notice to be emailed to the active members.",
    ),
    Column(
        "published_by_id",
        String(36),
        nullable=False,
        comment="Opaque arena_users id of the publisher; no FK on purpose, the notice outlives the account.",
    ),
    Column(
        "published_by_label",
        String(320),
        nullable=False,
        comment="Display name of the publisher, snapshotted at publish time.",
    ),
    Column(
        "published_at",
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    ),
)

Index(
    "ix_arena_class_announcements_class_published",
    arena_class_announcements.c.class_id,
    arena_class_announcements.c.published_at.desc(),
    arena_class_announcements.c.id.desc(),
)

arena_class_announcement_recipients = Table(
    "arena_class_announcement_recipients",
    metadata,
    Column(
        "announcement_id",
        String(36),
        ForeignKey("arena_class_announcements.id", ondelete="CASCADE"),
        primary_key=True,
        comment="FK to the class notice.",
    ),
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="FK to the Arena user the notice is addressed to.",
    ),
    Column(
        "required",
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="Copy of the immutable notice flag, so pending lookups need no join.",
    ),
    Column(
        "added_at",
        DateTime(timezone=True),
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
        comment="When the user became a recipient: at publication or at enrolment.",
    ),
    Column(
        "first_viewed_at",
        DateTime(timezone=True),
        nullable=True,
        comment="First time the notice body was shown to the user; never overwritten.",
    ),
    Column(
        "acknowledged_at",
        DateTime(timezone=True),
        nullable=True,
        comment="When the user explicitly acknowledged a compulsory notice; never overwritten.",
    ),
    Index("ix_arena_class_announcement_recipients_user", "user_id"),
    Index(
        "ix_arena_class_announcement_recipients_pending",
        "user_id",
        postgresql_where=text("required AND acknowledged_at IS NULL"),
        sqlite_where=text("required AND acknowledged_at IS NULL"),
    ),
)
