#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table for the per-user AI backend credit balance."""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Column, ForeignKey, Integer, String, Table, text

from .._base import metadata

arena_user_ai_credits = Table(
    "arena_user_ai_credits",
    metadata,
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "ai_backend_credits",
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Number of AI credits available to use backend API Key",
    ),
    CheckConstraint("ai_backend_credits >= 0", name="ck_arena_user_ai_credits_balance_nonnegative"),
    comment="AI backend credit balance per user; kept apart from arena_users so top-ups, consumption and "
    "refunds leave the account row and its updated_at untouched. History lives in arena_ai_credit_transactions.",
)
