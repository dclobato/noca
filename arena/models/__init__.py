#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena ORM model exports."""

from .arena_affiliations import ArenaAffiliation
from .arena_ai_credit_transactions import ArenaAiCreditTransaction
from .arena_auth_records import ArenaBackup2FA, ArenaLoginHistory
from .arena_badges import ArenaUserBadge
from .arena_class_announcements import ArenaClassAnnouncement, ArenaClassAnnouncementRecipient
from .arena_classes import (
    ArenaClass,
    ArenaClassMembership,
    ArenaClassRegistrationRequest,
)
from .arena_notifications import ArenaNotification
from .arena_problem_set_feedback import ArenaProblemSetStudentFeedback
from .arena_problem_set_snapshots import (
    ArenaProblemSetProblemSnapshot,
    ArenaProblemSetUserSnapshot,
)
from .arena_problem_sets import ArenaProblemSet
from .arena_problems import (
    ArenaCategory,
    ArenaCollection,
    ArenaProblem,
    ArenaRatingProblem,
    ArenaTestCase,
)
from .arena_submissions import (
    ArenaSubmission,
    ArenaSubmissionAIReview,
    ArenaSubmissionJudgment,
    ArenaSubmissionOutputCheckerAttempt,
    ArenaSubmissionTeacherFeedback,
    ArenaSubmissionTestResult,
    ArenaUserSolvedProblem,
    ArenaUserTriedProblem,
)
from .arena_user_ai_credits import ArenaUserAiCredits
from .arena_user_auth_state import ArenaUserAuthState
from .arena_user_google_identity import ArenaUserGoogleIdentity
from .arena_user_rating import ArenaUserRating
from .arena_user_reputation import ArenaUserReputation
from .arena_users import ArenaUser

__all__ = [
    "ArenaAffiliation",
    "ArenaAiCreditTransaction",
    "ArenaBackup2FA",
    "ArenaClass",
    "ArenaClassAnnouncement",
    "ArenaClassAnnouncementRecipient",
    "ArenaClassMembership",
    "ArenaClassRegistrationRequest",
    "ArenaLoginHistory",
    "ArenaNotification",
    "ArenaProblemSet",
    "ArenaProblemSetProblemSnapshot",
    "ArenaProblemSetStudentFeedback",
    "ArenaProblemSetUserSnapshot",
    "ArenaCategory",
    "ArenaCollection",
    "ArenaProblem",
    "ArenaRatingProblem",
    "ArenaSubmission",
    "ArenaSubmissionAIReview",
    "ArenaSubmissionJudgment",
    "ArenaSubmissionTeacherFeedback",
    "ArenaSubmissionOutputCheckerAttempt",
    "ArenaSubmissionTestResult",
    "ArenaTestCase",
    "ArenaUser",
    "ArenaUserBadge",
    "ArenaUserGoogleIdentity",
    "ArenaUserAiCredits",
    "ArenaUserAuthState",
    "ArenaUserRating",
    "ArenaUserReputation",
    "ArenaUserSolvedProblem",
    "ArenaUserTriedProblem",
]
