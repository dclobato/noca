#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Singleton state row for the rating worker's badge-assignment loop.

Holds the incremental-pass watermark (``last_processed_at``) and the timestamp of
the last full reconciliation (``last_reconciled_at``). A ``CHECK`` constraint pins
the table to a single row keyed by the fixed id ``"singleton"`` so the rating
worker can read-modify-write it under ``SELECT ... FOR UPDATE`` to serialize cycles.

The ``pass_*`` columns are the durable progress of a full pass committed in pages
(#323). They are all ``NULL`` while no pass is pending. ``pass_cursor`` is the last
user id whose page committed, and the only record of progress: a pass never infers
it from the badges that exist.
"""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Column, DateTime, Integer, String, Table

from .._base import _updated_at_column, metadata

#: The only id this table ever holds; see the CHECK constraint below.
BADGE_CYCLE_STATE_ID = "singleton"

arena_badge_cycle_state = Table(
    "arena_badge_cycle_state",
    metadata,
    Column(
        "id",
        String(16),
        primary_key=True,
        comment="Fixed singleton key; always 'singleton'.",
    ),
    Column(
        "last_processed_at",
        DateTime(timezone=True),
        nullable=True,
        comment="High-watermark: max judgment finished_at processed by the incremental pass.",
    ),
    Column(
        "last_reconciled_at",
        DateTime(timezone=True),
        nullable=True,
        comment="Timestamp of the last full reconciliation pass over all AC history.",
    ),
    Column("pass_id", String(36), nullable=True, comment="Identity of the pending full pass; NULL when none."),
    Column(
        "pass_now",
        DateTime(timezone=True),
        nullable=True,
        comment="Logical instant of the pending pass, reused by every page and on resume.",
    ),
    Column(
        "pass_started_at",
        DateTime(timezone=True),
        nullable=True,
        comment="When the pending pass began; the watermark never passes it on completion.",
    ),
    Column(
        "pass_rules_version",
        Integer,
        nullable=True,
        comment="BADGE_RULES_VERSION the pending pass was created with; another version abandons it.",
    ),
    Column(
        "pass_cursor",
        String(36),
        nullable=True,
        comment="Last user id whose page committed; NULL until the first page commits.",
    ),
    Column("pass_batches", Integer, nullable=True, comment="Pages committed by the pending pass."),
    Column("pass_inserted", Integer, nullable=True, comment="Badges inserted by the pending pass so far."),
    Column("pass_reanchored", Integer, nullable=True, comment="Badges re-anchored by the pending pass so far."),
    Column("pass_revoked", Integer, nullable=True, comment="Badges revoked by the pending pass so far."),
    Column("pass_notified", Integer, nullable=True, comment="Users notified by the pending pass so far."),
    Column("pass_attempts", Integer, nullable=True, comment="Starts and resumes of the pending pass."),
    _updated_at_column(),
    CheckConstraint("id = 'singleton'", name="ck_arena_badge_cycle_state_singleton"),
)

#: The durable progress columns of a pending pass, cleared together when it ends.
BADGE_PASS_COLUMNS = (
    "pass_id",
    "pass_now",
    "pass_started_at",
    "pass_rules_version",
    "pass_cursor",
    "pass_batches",
    "pass_inserted",
    "pass_reanchored",
    "pass_revoked",
    "pass_notified",
    "pass_attempts",
)
