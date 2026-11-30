#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""One definition of a custom-validator table, built once per identity domain.

Contest and Arena store validator revisions in identically shaped tables
(``problem_custom_validators`` and ``arena_problem_custom_validators``). Both are
built here so their columns and constraints cannot drift apart.

Each row holds an active revision and a staged candidate awaiting compilation.
A composite foreign key keeps the row's strategy aligned with its problem.
"""

from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    MetaData,
    String,
    Table,
    Text,
)
from sqlalchemy import Enum as SAEnum

from shared.enumerations import CustomValidatorActiveState, CustomValidatorCandidateState, ProblemValidatorType

from ._base import _created_at_column, _updated_at_column


def build_custom_validator_table(
    metadata: MetaData,
    *,
    name: str,
    problem_table: str,
    constraint_prefix: str,
    allow_validated_candidate: bool = False,
) -> Table:
    """Build one domain's custom-validator table.

    Args:
        metadata: The shared schema metadata.
        name: The table name.
        problem_table: The owning problem table, which must declare a unique
            ``(id, validator_type)`` index.
        constraint_prefix: Prefix of the CHECK and FK names, e.g.
            ``"problem_custom_validator"``.

    Returns:
        Table: The table, registered on ``metadata``.
    """
    validated = (
        " OR (candidate_state = 'VALIDATED' AND candidate_compile_log IS NULL AND candidate_validated_at IS NOT NULL)"
        if allow_validated_candidate
        else ""
    )
    return Table(
        name,
        metadata,
        Column("problem_id", String(36), ForeignKey(f"{problem_table}.id", ondelete="CASCADE"), primary_key=True),
        Column(
            "validator_type",
            SAEnum(ProblemValidatorType, values_callable=lambda e: [m.value for m in e]),
            nullable=False,
            comment="Copy of the problem's immutable strategy, fenced by a composite FK.",
        ),
        Column("active_language_id", String(64), ForeignKey("languages.id", ondelete="RESTRICT"), nullable=True),
        Column("active_source", Text, nullable=True),
        Column(
            "active_state",
            SAEnum(CustomValidatorActiveState, values_callable=lambda e: [m.value for m in e]),
            nullable=True,
        ),
        Column("active_validated_at", DateTime(timezone=True), nullable=True),
        Column("candidate_language_id", String(64), ForeignKey("languages.id", ondelete="RESTRICT"), nullable=True),
        Column("candidate_source", Text, nullable=True),
        Column("candidate_token", String(36), nullable=True, unique=True),
        Column(
            "candidate_state",
            SAEnum(CustomValidatorCandidateState, values_callable=lambda e: [m.value for m in e]),
            nullable=True,
        ),
        Column("candidate_compile_log", Text, nullable=True),
        Column("candidate_validated_at", DateTime(timezone=True), nullable=True),
        _created_at_column(),
        _updated_at_column(),
        ForeignKeyConstraint(
            ["problem_id", "validator_type"],
            [f"{problem_table}.id", f"{problem_table}.validator_type"],
            ondelete="CASCADE",
            name=f"fk_{constraint_prefix}_strategy",
        ),
        CheckConstraint(
            "(active_language_id IS NULL AND active_source IS NULL AND active_state IS NULL "
            "AND active_validated_at IS NULL) OR "
            "(active_language_id IS NOT NULL AND active_source IS NOT NULL AND active_state IS NOT NULL "
            "AND active_validated_at IS NOT NULL)",
            name=f"ck_{constraint_prefix}_active_complete",
        ),
        CheckConstraint(
            "(candidate_language_id IS NULL AND candidate_source IS NULL AND candidate_token IS NULL "
            "AND candidate_state IS NULL AND candidate_compile_log IS NULL AND candidate_validated_at IS NULL) OR "
            "(candidate_language_id IS NOT NULL AND candidate_source IS NOT NULL "
            "AND candidate_token IS NOT NULL AND ((candidate_state = 'PENDING' "
            "AND candidate_compile_log IS NULL AND candidate_validated_at IS NULL) OR "
            "(candidate_state = 'INVALID' AND candidate_compile_log IS NOT NULL "
            "AND candidate_validated_at IS NOT NULL)" + validated + "))",
            name=f"ck_{constraint_prefix}_candidate_complete",
        ),
    )
