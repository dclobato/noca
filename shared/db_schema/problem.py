#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy import Enum as SAEnum

from shared.enumerations import (
    ProblemValidatorType,
    ProfilingStatus,
    Verdict,
)

from ._base import _created_at_column, _id_column, _updated_at_column, metadata
from ._custom_validator_table import build_custom_validator_table
from ._output_checker_attempt_table import (
    build_output_checker_attempt_table,
    internal_failure_check,
    internal_failure_column,
)

_artifact_generation_type = BigInteger().with_variant(Integer, "sqlite")

problems = Table(
    "problems",
    metadata,
    _id_column(),
    Column("contest_id", String(36), ForeignKey("contests.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("title", String(256), nullable=False),
    Column(
        "time_limit_ms",
        Integer,
        nullable=False,
        default=1000,
        comment="Base time limit in ms. Per-language overrides in problem_language_limits.",
    ),
    Column(
        "memory_limit_kb",
        Integer,
        nullable=False,
        default=262144,
        comment="Memory limit in KB, enforced by cgroup. Per-language overrides in problem_language_limits.",
    ),
    Column(
        "pids_limit",
        Integer,
        nullable=False,
        default=64,
        comment="Max processes/threads via cgroup pids controller. Per-language overrides in problem_language_limits",
    ),
    Column(
        "output_limit_in_bytes",
        Integer,
        nullable=False,
        default=65536,
        server_default="65536",
        comment="Max stdout bytes. Per-language overrides in problem_language_limits.",
    ),
    Column("author", String(256), nullable=True),
    Column("notes", String(512), nullable=True),
    Column("editorial", Text, nullable=True, comment="Optional editor-only Markdown solution guide."),
    Column("color", String(7), nullable=False, comment="Balloon color, e.g. '#ff0000'"),
    Column("problem_image_base64", Text, nullable=True, comment="BASE-64 encoded image for the statement."),
    Column(
        "problem_image_mime",
        String(129),
        nullable=True,
        default=None,
        comment="MIME type of the problem statement image, used to serve the image correctly.",
    ),
    Column(
        "problem_image_caption",
        String(512),
        nullable=True,
        default=None,
        comment="Optional caption displayed below the problem image.",
    ),
    Column(
        "ordinal",
        Integer,
        nullable=False,
        default=0,
        comment="1-based display order within the contest. Label (A, B, C...) is derived from this.",
    ),
    Column(
        "validator_type",
        SAEnum(ProblemValidatorType, values_callable=lambda e: [m.value for m in e]),
        nullable=False,
        comment="Stored, immutable validation strategy; never inferred from validator source.",
    ),
    Column(
        "artifact_generation",
        _artifact_generation_type,
        nullable=False,
        default=0,
        server_default="0",
        comment="Monotonic fence bumped by each editor save that promotes artifacts.",
    ),
    Column(
        "public_export_generation",
        _artifact_generation_type,
        nullable=False,
        default=0,
        server_default="0",
        comment="Monotonic counter bumped by every change that alters the public problem package.",
    ),
    _created_at_column(),
    _updated_at_column(),
    UniqueConstraint("contest_id", "ordinal", name="uq_problems_contest_ordinal"),
    CheckConstraint("ordinal >= 1", name="ck_problems_ordinal_positive"),
    CheckConstraint("time_limit_ms >= 1", name="ck_problems_time_limit_positive"),
    CheckConstraint("memory_limit_kb >= 1", name="ck_problems_memory_limit_positive"),
    CheckConstraint("pids_limit >= 1", name="ck_problems_pids_limit_positive"),
    CheckConstraint("output_limit_in_bytes >= 1", name="ck_problems_output_limit_positive"),
    # The target of the validator table's composite strategy FK.
    Index("uq_problems_id_validator_type", "id", "validator_type", unique=True),
)

problem_custom_validators = build_custom_validator_table(
    metadata,
    name="problem_custom_validators",
    problem_table="problems",
    constraint_prefix="problem_custom_validator",
    allow_validated_candidate=True,
)

test_cases = Table(
    "test_cases",
    metadata,
    _id_column(),
    Column("problem_id", String(36), ForeignKey("problems.id", ondelete="CASCADE"), nullable=False, index=True),
    Column(
        "ordinal",
        Integer,
        nullable=False,
        comment="1-based execution order. Files: {problem_id}/{ordinal:03d}.in|out",
    ),
    Column(
        "is_sample",
        Boolean,
        nullable=False,
        default=False,
        comment="Sample cases are shown to contestants; secret cases are not.",
    ),
    Column("input_size_bytes", Integer, nullable=True),
    Column("output_size_bytes", Integer, nullable=True),
    Column("reference_size_bytes", Integer, nullable=True),
    Column(
        "explanation",
        Text,
        nullable=True,
        comment="Optional author note explaining why this test case has its expected output.",
    ),
    _created_at_column(),
    _updated_at_column(),
    UniqueConstraint("problem_id", "ordinal", name="uq_test_cases_problem_ordinal"),
    CheckConstraint("ordinal >= 1", name="ck_test_cases_ordinal_positive"),
)

problem_sample_interactions = Table(
    "problem_sample_interactions",
    metadata,
    _id_column(),
    Column("problem_id", String(36), ForeignKey("problems.id", ondelete="CASCADE"), nullable=False, index=True),
    Column(
        "ordinal",
        Integer,
        nullable=False,
        comment="1-based display order among the problem's sample interactions.",
    ),
    Column(
        "transcript",
        JSON,
        nullable=False,
        comment="{'lines': [{'dir': 'user'|'validator', 'line': str}], 'truncated': bool}",
    ),
    Column(
        "explanation",
        Text,
        nullable=True,
        comment="Optional author note explaining this sample interaction.",
    ),
    Column(
        "hidden_at",
        DateTime(timezone=True),
        nullable=True,
        comment="Time when the interaction was hidden after its custom validator was removed.",
    ),
    _created_at_column(),
    _updated_at_column(),
    UniqueConstraint("problem_id", "ordinal", name="uq_problem_sample_interactions_problem_ordinal"),
    CheckConstraint("ordinal >= 1", name="ck_problem_sample_interactions_ordinal_positive"),
)

problem_language_limits = Table(
    "problem_language_limits",
    metadata,
    Column("problem_id", String(36), ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True),
    Column("language_id", String(64), ForeignKey("languages.id", ondelete="RESTRICT"), primary_key=True),
    Column("time_limit_ms", Integer, nullable=False),
    Column("memory_limit_kb", Integer, nullable=False),
    Column("pids_limit", Integer, nullable=False),
    Column("output_limit_in_bytes", Integer, nullable=True),
    Column(
        "repetitions",
        Integer,
        nullable=False,
        comment=(
            "How many times each test case is run for this problem/language pair. The stored "
            "time_limit_ms is the limit for one of those runs, so the case budget is their product."
        ),
    ),
    _created_at_column(),
    _updated_at_column(),
    CheckConstraint("repetitions >= 1", name="ck_problem_language_limits_repetitions_positive"),
    CheckConstraint("time_limit_ms >= 1", name="ck_problem_language_limits_time_limit_positive"),
    CheckConstraint("memory_limit_kb >= 1", name="ck_problem_language_limits_memory_limit_positive"),
    CheckConstraint("pids_limit >= 1", name="ck_problem_language_limits_pids_limit_positive"),
    # NULL stays legal here: it means "inherit the problem's limit".
    CheckConstraint("output_limit_in_bytes >= 1", name="ck_problem_language_limits_output_limit_positive"),
)

profiling_runs = Table(
    "profiling_runs",
    metadata,
    _id_column(),
    Column("problem_id", String(36), ForeignKey("problems.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("language_id", String(64), ForeignKey("languages.id", ondelete="RESTRICT"), nullable=False, index=True),
    Column("source_code", Text, nullable=False),
    Column("source_hash", String(64), nullable=False),
    Column(
        "status",
        SAEnum(ProfilingStatus, values_callable=lambda e: [m.value for m in e]),
        nullable=False,
        default=ProfilingStatus.QUEUED,
        server_default=ProfilingStatus.QUEUED.value,
    ),
    Column("safety_factor", Float, nullable=False, default=1.5, server_default="1.5"),
    Column(
        "repetitions",
        Integer,
        nullable=False,
        default=1,
        server_default="1",
        comment=(
            "Repetitions this run measured each test case across, frozen when the run "
            "started. The stored limit is a per-run mean, so anyone recomputing the "
            "suggestion has to divide by this -- and reading the language registry's "
            "current default instead would drift the moment that default is edited."
        ),
    ),
    Column("worker_id", String(200), nullable=True),
    Column(
        "attempt_token",
        String(72),
        nullable=True,
        comment=(
            "Attempt-scoped claim stamped at dispatch. Identifies one attempt at this run, "
            "not one worker: two attempts may share a worker_id (same host and process). "
            "Every later write of that attempt is fenced on it, so an attempt whose claim "
            "was taken over by a reaper requeue cannot mutate the run."
        ),
    ),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("error_message", Text, nullable=True),
    Column("compile_log", Text, nullable=True),
    Column(
        "triggered_by_user_id",
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    ),
    _created_at_column(),
    _updated_at_column(),
)

profiling_case_results = Table(
    "profiling_case_results",
    metadata,
    _id_column(),
    Column(
        "profiling_run_id",
        String(36),
        ForeignKey("profiling_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("test_case_id", String(36), ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("ordinal", Integer, nullable=False),
    Column("total_wall_time_ms", Integer, nullable=True),
    Column("peak_memory_kb", Integer, nullable=True),
    Column("peak_output_bytes", Integer, nullable=True),
    Column("peak_pids", Integer, nullable=True),
    Column(
        "verdict",
        SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]),
        nullable=True,
        comment="Null only when internal_failure is set: the output checker failed, not the reference.",
    ),
    Column("exit_code", Integer, nullable=True),
    Column("stdout_excerpt", Text, nullable=True, comment="Bounded contestant stdout of the last repetition."),
    Column("stderr_excerpt", Text, nullable=True, comment="Bounded contestant stderr."),
    internal_failure_column(),
    _created_at_column(),
    UniqueConstraint("profiling_run_id", "test_case_id", name="uq_profiling_case_results_case"),
    internal_failure_check("profiling_case_results"),
)

profiling_output_checker_attempts = build_output_checker_attempt_table(
    metadata,
    name="profiling_output_checker_attempts",
    owner_column="profiling_run_id",
    owner_table="profiling_runs",
    prefix="profiling_output_checker",
)

problem_categories = Table(
    "problem_categories",
    metadata,
    _id_column(),
    Column("name", String(48), nullable=False),
    _created_at_column(),
    _updated_at_column(),
    UniqueConstraint("name", name="uq_problem_categories_name"),
)

problem_categories_map = Table(
    "problem_categories_map",
    metadata,
    Column("problem_id", String(36), ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True),
    Column("category_id", String(36), ForeignKey("problem_categories.id", ondelete="CASCADE"), primary_key=True),
)
