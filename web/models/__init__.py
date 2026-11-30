#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from web.models._base import AuditMixin, UUIDPrimaryKeyMixin, _new_uuid, _utcnow
from web.models.clarification import Clarification
from web.models.contest import Contest
from web.models.contest_event import ContestEvent
from web.models.judgment_recovery import JudgmentRecoveryBatch, JudgmentRecoveryBatchItem
from web.models.language import Language
from web.models.output_checker_attempt import SubmissionOutputCheckerAttempt
from web.models.problem import (
    Problem,
    ProblemCategory,
    ProblemLanguageLimit,
    ProblemLimitChangeBatch,
    ProblemLimitChangeBatchLanguage,
    ProblemLimitChangeBatchSubmission,
    ProblemTestCase,
    ProfilingCaseResult,
    ProfilingRun,
)
from web.models.site import Site
from web.models.site_secret import SiteSecret
from web.models.solution_test import SolutionTestCaseResult, SolutionTestRun
from web.models.submission import (
    HumanSubmissionConfirmation,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    SubmissionTestResult,
    VerdictOverride,
)
from web.models.users import BaseUser, Login_History, UberAdmin, User, UserMedia

# Registers the submission ``before_flush`` invariants and audit hook (import for side effect).
from web.models import submission_invariants as _submission_invariants  # noqa: E402, F401  isort: skip

__all__ = [
    "AuditMixin",
    "BaseUser",
    "Clarification",
    "Contest",
    "ContestEvent",
    "HumanSubmissionConfirmation",
    "JudgmentRecoveryBatch",
    "JudgmentRecoveryBatchItem",
    "Language",
    "Login_History",
    "Problem",
    "ProblemCategory",
    "ProblemLimitChangeBatch",
    "ProblemLimitChangeBatchLanguage",
    "ProblemLimitChangeBatchSubmission",
    "ProblemLanguageLimit",
    "ProblemTestCase",
    "ProfilingCaseResult",
    "ProfilingRun",
    "SolutionTestCaseResult",
    "SolutionTestRun",
    "Submission",
    "SubmissionJudgment",
    "SubmissionJudgmentAudit",
    "SubmissionOutputCheckerAttempt",
    "SubmissionTestResult",
    "Site",
    "SiteSecret",
    "VerdictOverride",
    "UUIDPrimaryKeyMixin",
    "UberAdmin",
    "User",
    "UserMedia",
    "_new_uuid",
    "_utcnow",
]
