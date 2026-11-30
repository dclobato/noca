#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""SQLAlchemy Core schema definitions for the Arena module."""

from .arena_ai_batch_jobs import arena_ai_batch_jobs
from .arena_ai_credit_transactions import arena_ai_credit_transactions
from .arena_ai_review_requests import arena_ai_review_requests
from .arena_badge_cycle_state import arena_badge_cycle_state
from .arena_badges import arena_user_badges
from .arena_class_announcement_email_outbox import arena_class_announcement_email_outbox
from .arena_class_announcements import arena_class_announcement_recipients, arena_class_announcements
from .arena_classes import (
    arena_class_memberships,
    arena_class_registration_requests,
    arena_classes,
    arena_problem_set_languages,
    arena_problem_set_problems,
    arena_problem_sets,
)
from .arena_heatmap import arena_user_submission_heatmap
from .arena_notifications import arena_notifications
from .arena_problem_favorites import arena_problem_favorites
from .arena_problem_set_feedback import arena_problem_set_student_feedback
from .arena_problem_set_snapshots import (
    arena_problem_set_membership_snapshots,
    arena_problem_set_problem_snapshots,
    arena_problem_set_result_snapshots,
    arena_problem_set_user_snapshots,
    arena_problem_set_verdict_count_snapshots,
)
from .arena_problems import (
    arena_collections,
    arena_problem_categories,
    arena_problem_category_map,
    arena_problem_custom_validators,
    arena_problem_ratings,
    arena_problems,
    arena_sample_interactions,
    arena_test_cases,
)
from .arena_rating_cycle_state import arena_rating_cycle_state
from .arena_rating_history import (
    arena_affiliation_rating_history,
    arena_problem_rating_history,
    arena_user_rating_history,
)
from .arena_search_indexes import arena_search_indexes
from .arena_similarity import arena_similarity_pairs, arena_similarity_runs
from .arena_statistics import arena_problem_statistics
from .arena_submissions import (
    arena_problem_solvers,
    arena_problem_tried,
    arena_submission_ai_reviews,
    arena_submission_interactive_attempts,
    arena_submission_judgments,
    arena_submission_output_checker_attempts,
    arena_submission_teacher_feedback,
    arena_submission_test_results,
    arena_submissions,
)
from .arena_user_ai_credits import arena_user_ai_credits
from .arena_user_auth_state import arena_user_auth_state
from .arena_user_google_identities import arena_user_google_identities
from .arena_user_ratings import arena_user_ratings
from .arena_user_reputation import arena_user_reputation
from .arena_user_statistics import arena_user_statistics
from .arena_username_reservations import arena_username_reservations
from .arena_users import (
    arena_affiliations,
    arena_backup_2fa,
    arena_login_history,
    arena_throttle_secret_versions,
    arena_user_throttle_hashes,
    arena_users,
)
from .arena_worker_control import arena_worker_command_audit, arena_worker_pause_state

__all__ = [
    "arena_affiliation_rating_history",
    "arena_ai_batch_jobs",
    "arena_ai_credit_transactions",
    "arena_ai_review_requests",
    "arena_affiliations",
    "arena_badge_cycle_state",
    "arena_class_announcement_email_outbox",
    "arena_class_announcement_recipients",
    "arena_class_announcements",
    "arena_class_memberships",
    "arena_class_registration_requests",
    "arena_classes",
    "arena_problem_favorites",
    "arena_problem_set_problem_snapshots",
    "arena_problem_set_membership_snapshots",
    "arena_problem_set_result_snapshots",
    "arena_problem_set_student_feedback",
    "arena_problem_set_languages",
    "arena_problem_set_problems",
    "arena_problem_set_user_snapshots",
    "arena_problem_set_verdict_count_snapshots",
    "arena_problem_sets",
    "arena_backup_2fa",
    "arena_login_history",
    "arena_notifications",
    "arena_collections",
    "arena_problem_categories",
    "arena_problem_custom_validators",
    "arena_problem_category_map",
    "arena_problem_rating_history",
    "arena_problem_ratings",
    "arena_problem_solvers",
    "arena_problem_statistics",
    "arena_rating_cycle_state",
    "arena_problem_tried",
    "arena_problems",
    "arena_submission_ai_reviews",
    "arena_submission_judgments",
    "arena_submission_interactive_attempts",
    "arena_submission_output_checker_attempts",
    "arena_submission_teacher_feedback",
    "arena_submission_test_results",
    "arena_sample_interactions",
    "arena_search_indexes",
    "arena_similarity_pairs",
    "arena_similarity_runs",
    "arena_submissions",
    "arena_test_cases",
    "arena_user_badges",
    "arena_user_google_identities",
    "arena_user_rating_history",
    "arena_user_reputation",
    "arena_user_submission_heatmap",
    "arena_user_statistics",
    "arena_throttle_secret_versions",
    "arena_user_throttle_hashes",
    "arena_user_ai_credits",
    "arena_user_auth_state",
    "arena_user_ratings",
    "arena_users",
    "arena_username_reservations",
    "arena_worker_command_audit",
    "arena_worker_pause_state",
]
