#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table for day-to-day authentication state kept apart from the account row."""

from __future__ import annotations

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Table, text

from .._base import metadata

arena_user_auth_state = Table(
    "arena_user_auth_state",
    metadata,
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "ultimo_login",
        DateTime(timezone=True),
        nullable=True,
        default=None,
        comment="Timestamp of the most recent successful login",
    ),
    Column(
        "ultimo_otp",
        String(6),
        nullable=True,
        default=None,
        comment="Last used OTP code; prevents replay attacks within the same time window",
    ),
    Column(
        "session_version",
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Incremented on each password change or session invalidation; JWT tokens carrying an older "
        "version are rejected",
    ),
    Column(
        "precisa_trocar_senha",
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="Forces a password change on the next login",
    ),
    Column(
        "dta_marcacao_troca_senha",
        DateTime(timezone=True),
        nullable=True,
        default=None,
        comment="Timestamp when the forced password change flag was set",
    ),
    CheckConstraint(
        "session_version >= 0 AND session_version < 65536", name="ck_arena_user_auth_state_session_version"
    ),
    comment="Login, OTP-replay, session-version and forced-password-change state per user; kept apart from "
    "arena_users so these frequent writes leave the account row and its updated_at untouched.",
)
