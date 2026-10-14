#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table definitions for Arena similarity results.

The similarity worker analyses a problem set once it is closed and snapshotted
and stores the outcome here. The two tables are derived data of one closure:

  - arena_similarity_runs: one row per problem set, the final state of its
    analysis (completed or failed) with the closure it was computed for.
  - arena_similarity_pairs: one row per (problem set, problem, pair of users),
    the highest similarity score of the pair on that problem and the two
    submissions that produced it.

A reader tells four situations apart: no run row (not analysed yet), a failed
run (no pair rows), a completed run (possibly with no pair rows at all), and a
purged problem (its membership snapshot has ``problem_id`` NULL and it has no
pair rows, which is not a score of zero).

No source code, syntax tree or aggregate is stored. Enrolment is never
consulted: readers project the pairs onto the current roster.
"""

from __future__ import annotations

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    Text,
)

from .._base import _created_at_column, metadata

arena_similarity_runs = Table(
    "arena_similarity_runs",
    metadata,
    Column(
        "problem_set_id",
        String(36),
        ForeignKey("arena_problem_sets.id", ondelete="CASCADE"),
        primary_key=True,
        comment="FK to arena_problem_sets; at most one run per set.",
    ),
    Column("status", String(16), nullable=False, comment="Final state: 'completed' or 'failed'."),
    Column(
        "generation",
        String(160),
        nullable=False,
        comment="Identity of the closure the analysis was computed for.",
    ),
    Column(
        "membership_frozen_at",
        DateTime(timezone=True),
        nullable=False,
        comment="The set's freeze instant when the run was published.",
    ),
    Column("started_at", DateTime(timezone=True), nullable=False, comment="When the submissions were loaded."),
    Column("finished_at", DateTime(timezone=True), nullable=False, comment="When the run was published."),
    Column("dolos_version", String(32), nullable=True, comment="Dolos CLI version; NULL for a failed run."),
    Column(
        "engine_adapter_version",
        Integer,
        nullable=True,
        comment="similarity.engine ENGINE_ADAPTER_VERSION; NULL for a failed run.",
    ),
    Column(
        "engine_parameters",
        JSON,
        nullable=True,
        comment="Effective Dolos configuration by property name; NULL for a failed run.",
    ),
    Column(
        "analyzed_submission_count",
        Integer,
        nullable=False,
        comment="Submissions loaded for the analysis, whoever submitted them.",
    ),
    Column(
        "unsupported_submission_count",
        Integer,
        nullable=False,
        comment="Loaded submissions ignored because their language has no parser.",
    ),
    Column(
        "uncomparable_submission_count",
        Integer,
        nullable=False,
        comment="Analysed submissions that yielded no fingerprint and took part in no comparison.",
    ),
    Column("failure_code", String(64), nullable=True, comment="Engine error class name of a failed run."),
    Column("failure_message", Text, nullable=True, comment="Sanitised diagnostic of a failed run; never source code."),
    _created_at_column(),
    CheckConstraint("status IN ('completed', 'failed')", name="ck_arena_similarity_runs_status"),
    CheckConstraint(
        "analyzed_submission_count >= 0 AND unsupported_submission_count >= 0 AND uncomparable_submission_count >= 0",
        name="ck_arena_similarity_runs_counts",
    ),
    CheckConstraint(
        "status <> 'completed' OR (dolos_version IS NOT NULL AND engine_adapter_version IS NOT NULL "
        "AND engine_parameters IS NOT NULL AND failure_code IS NULL AND failure_message IS NULL)",
        name="ck_arena_similarity_runs_completed",
    ),
    CheckConstraint(
        "status <> 'failed' OR failure_code IS NOT NULL",
        name="ck_arena_similarity_runs_failed",
    ),
)

arena_similarity_pairs = Table(
    "arena_similarity_pairs",
    metadata,
    Column(
        "problem_set_id",
        String(36),
        ForeignKey("arena_similarity_runs.problem_set_id", ondelete="CASCADE"),
        primary_key=True,
        comment="FK to the run; pairs exist only under a completed run.",
    ),
    Column(
        "problem_id",
        String(36),
        ForeignKey("arena_problems.id", ondelete="CASCADE"),
        primary_key=True,
        comment="FK to arena_problems; purging the problem removes its pairs.",
    ),
    Column(
        "user_low_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The participant that sorts first in code-point order.",
    ),
    Column(
        "user_high_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The participant that sorts last in code-point order.",
    ),
    Column("score", Float(53), nullable=False, comment="Raw Dolos similarity in [0, 1]; zero is a real result."),
    Column(
        "submission_low_id",
        String(36),
        ForeignKey("arena_submissions.id", ondelete="CASCADE"),
        nullable=False,
        comment="Witness submitted by user_low_id.",
    ),
    Column(
        "submission_high_id",
        String(36),
        ForeignKey("arena_submissions.id", ondelete="CASCADE"),
        nullable=False,
        comment="Witness submitted by user_high_id.",
    ),
    # The problem must belong to the set's frozen composition. Reopening deletes
    # the membership rows, which takes the pairs with it.
    ForeignKeyConstraint(
        ["problem_set_id", "problem_id"],
        [
            "arena_problem_set_membership_snapshots.problem_set_id",
            "arena_problem_set_membership_snapshots.snapshot_problem_key",
        ],
        ondelete="CASCADE",
        name="fk_arena_similarity_pairs_membership",
    ),
    CheckConstraint("score >= 0 AND score <= 1", name="ck_arena_similarity_pairs_score"),
    CheckConstraint("user_low_id <> user_high_id", name="ck_arena_similarity_pairs_distinct"),
    # The engine's canonical order is plain code-point order, which a locale
    # collation does not reproduce; SQLite has no "C" collation to name.
    CheckConstraint(
        'user_low_id < user_high_id COLLATE "C"',
        name="ck_arena_similarity_pairs_canonical",
    ).ddl_if(dialect="postgresql"),
    Index("ix_arena_similarity_pairs_problem_id", "problem_id"),
    Index("ix_arena_similarity_pairs_user_low_id", "user_low_id"),
    Index("ix_arena_similarity_pairs_user_high_id", "user_high_id"),
    Index("ix_arena_similarity_pairs_submission_low_id", "submission_low_id"),
    Index("ix_arena_similarity_pairs_submission_high_id", "submission_high_id"),
)
