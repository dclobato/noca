#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table definition for Arena AI review requests (issue #298)."""

from __future__ import annotations

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Table, text

from .._base import _created_at_column, _id_column, metadata

arena_ai_review_requests = Table(
    "arena_ai_review_requests",
    metadata,
    _id_column(),
    Column(
        "submission_id",
        String(36),
        ForeignKey("arena_submissions.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK to arena_submissions. A submission may have many requests over time, one pending at most.",
    ),
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        nullable=False,
        comment="FK to arena_users. The submission owner who is charged (or whose key is used).",
    ),
    Column(
        "mode",
        String(16),
        nullable=False,
        comment="Delivery mode frozen at request time: 'batch' (windowed) or 'online' (immediate).",
    ),
    Column(
        "key_source",
        String(16),
        nullable=False,
        comment="API key origin frozen at request time: 'platform' (credits) or 'user' (personal key).",
    ),
    Column(
        "origin",
        String(24),
        nullable=False,
        server_default="user",
        comment="Who created the request: 'user' or 'admin_requeue'.",
    ),
    Column(
        "credits_charged",
        Integer,
        nullable=False,
        server_default="0",
        comment="Credits debited for this request; the amount refunded on terminal failure.",
    ),
    Column(
        "status",
        String(16),
        nullable=False,
        server_default="pending",
        comment="'pending', 'completed', 'failed' or 'expired'. Leaves 'pending' exactly once.",
    ),
    Column(
        "failure_reason",
        String(255),
        nullable=True,
        comment="Short failure description for the admin dashboard and diagnostics.",
    ),
    Column(
        "processing_attempts",
        Integer,
        nullable=False,
        server_default="0",
        comment="Durable count of processing starts, bounded by 1 + NOCA_AI_MAX_REQUEUE_COUNT.",
    ),
    Column(
        "batch_send_attempts",
        Integer,
        nullable=False,
        server_default="0",
        comment="Durable count of batch preparation/send attempts while staged, same bound.",
    ),
    Column(
        "adopted_legacy",
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment=(
            "True when the request was created at run time for a flag/job/batch row that predates request "
            "records. Only such requests may be bound by a legacy event that carries no request id."
        ),
    ),
    _created_at_column(),
    Column(
        "completed_at",
        DateTime(timezone=True),
        nullable=True,
        comment="Timestamp when the request left 'pending'.",
    ),
    CheckConstraint("mode IN ('batch', 'online')", name="ck_arena_ai_review_requests_mode"),
    CheckConstraint("key_source IN ('platform', 'user')", name="ck_arena_ai_review_requests_key_source"),
    CheckConstraint("origin IN ('user', 'admin_requeue')", name="ck_arena_ai_review_requests_origin"),
    CheckConstraint(
        "status IN ('pending', 'completed', 'failed', 'expired')", name="ck_arena_ai_review_requests_status"
    ),
    CheckConstraint("credits_charged >= 0", name="ck_arena_ai_review_requests_credits_charged"),
    Index("ix_arena_ai_review_requests_submission_id", "submission_id"),
    Index("ix_arena_ai_review_requests_user_id", "user_id"),
    Index(
        "uq_arena_ai_review_requests_one_pending",
        "submission_id",
        unique=True,
        postgresql_where=text("status = 'pending'"),
        sqlite_where=text("status = 'pending'"),
    ),
)
