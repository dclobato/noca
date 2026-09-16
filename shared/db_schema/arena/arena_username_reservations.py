#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Permanent, minimal reservations for handles of deleted Arena accounts."""

from sqlalchemy import Column, DateTime, String, Table, func

from .._base import metadata

arena_username_reservations = Table(
    "arena_username_reservations",
    metadata,
    Column("username", String(64), primary_key=True),
    Column("reserved_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
