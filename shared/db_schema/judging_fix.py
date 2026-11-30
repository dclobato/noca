#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Operational state for contest rejudges and judging-data fixes."""

from sqlalchemy import BigInteger, Column, ForeignKey, Index, Integer, String, Table

from ._base import metadata

judging_fixes = Table(
    "judging_fixes",
    metadata,
    Column("event_id", String(36), ForeignKey("contest_events.id", ondelete="CASCADE"), primary_key=True),
    Column("problem_id", String(36), ForeignKey("problems.id", ondelete="CASCADE"), nullable=False),
    Column("generation", BigInteger().with_variant(Integer, "sqlite"), nullable=False),
    Index("ix_judging_fixes_problem_id", "problem_id"),
)

judging_fix_accepted_teams = Table(
    "judging_fix_accepted_teams",
    metadata,
    Column("event_id", String(36), ForeignKey("judging_fixes.event_id", ondelete="CASCADE"), primary_key=True),
    Column("team_id", String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
)


pending_rejudges = Table(
    "pending_rejudges",
    metadata,
    Column("event_id", String(36), ForeignKey("contest_events.id", ondelete="CASCADE"), primary_key=True),
    Column("problem_id", String(36), ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True),
    Index("ix_pending_rejudges_problem_id", "problem_id"),
)
