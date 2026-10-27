#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Collection reference information; low-churn data uses default autovacuum."""

from sqlalchemy import CheckConstraint, Column, String, Table, Text

from .._base import _created_at_column, _id_column, _updated_at_column, metadata

arena_collections = Table(
    "arena_collections",
    metadata,
    _id_column(),
    Column(
        "name",
        String(128),
        nullable=False,
        unique=True,
        comment="Human-readable collection name shown to users, e.g. 'Maratona SBC'.",
    ),
    Column(
        "slug",
        String(128),
        nullable=False,
        unique=True,
        comment="URL-safe identifier for the collection (lowercase, hyphens).",
    ),
    Column("url", String(500), nullable=True),
    Column("description", Text, nullable=False, default="", server_default=""),
    Column("logo_base64", Text, nullable=True),
    Column("logo_thumbnail_base64", Text, nullable=True),
    Column("logo_mime", String(129), nullable=True),
    _created_at_column(),
    _updated_at_column(),
    CheckConstraint("(logo_base64 IS NULL) = (logo_mime IS NULL)", name="ck_arena_collections_logo_pair"),
)
