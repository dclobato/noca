#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table for rating and streak state derived by the rating worker."""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKey, Integer, String, Table, text

from .._base import metadata

arena_user_ratings = Table(
    "arena_user_ratings",
    metadata,
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "dta_rating_update",
        DateTime(timezone=True),
        nullable=True,
        comment="Timestamp when the user's rating was last recomputed; streak updates never change it",
    ),
    Column(
        "user_rating",
        Integer,
        nullable=True,
        default=0,
        server_default=text("0"),
        comment="User's rating computed by the rating loop",
    ),
    Column(
        "solved_problems",
        Integer,
        nullable=True,
        default=0,
        server_default=text("0"),
        comment="Number of problems solved, as counted by the rating loop",
    ),
    Column(
        "current_streak",
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Consecutive solve-day streak ending at last_ac_date; recomputed by the rating badge loop",
    ),
    Column(
        "longest_streak",
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Longest consecutive solve-day run ever achieved; basis for STRIKE badges",
    ),
    Column(
        "last_ac_date",
        Date,
        nullable=True,
        default=None,
        comment="Local-timezone date of the user's most recent accepted submission (badge streaks)",
    ),
    CheckConstraint("current_streak >= 0", name="ck_arena_user_ratings_current_streak"),
    CheckConstraint("longest_streak >= 0", name="ck_arena_user_ratings_longest_streak"),
    comment="Rating and streak state derived per user; kept apart from arena_users so worker writes leave "
    "account rows and their updated_at untouched.",
)
