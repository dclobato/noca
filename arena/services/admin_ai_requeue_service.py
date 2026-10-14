#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The admin counterpart to the AI-review request workflow.

``arena.services.ai_review_request_service`` owns the user-facing path and its
docstring argues three invariants this module deliberately breaks: it refuses a
submission the caller does not own, it answers ``PENDING`` rather than acting,
and it derives the key mode from the caller. An administrator requeueing someone
else's failed review needs the opposite of all three, so the workflow is written
out here instead of being folded into that function behind policy flags. Only
``submission_lookup`` is shared.

Two decisions are load-bearing:

- **The owner is locked before the submission, and before its balance changes.**
  ``shared.services.arena_account_lifecycle`` sets the repository-wide order --
  users before submissions -- and ``lock_arena_submission`` implements it, so
  account deletion and every aiassistant writer take the owner first. Acquiring
  the submission lock first would invert that order and deadlock against them.
  The owner lock also has to precede the credit mutation: ``top_up_ai_credits``
  increments the ``ArenaUser`` object it is handed and flushes with no lock of
  its own, and ``consume_ai_credit`` takes one only afterwards, so without a
  lock already held a concurrent credit change could be overwritten by a flush
  computed from stale state.
- **The requeue is a new request, always in ``batch`` mode with the platform
  key** (origin ``admin_requeue``, 1 credit), whatever the mode of the request
  that failed. The grant and the consumption are linked to it. Because the
  frozen mode and key origin live in ``arena_ai_review_requests``, the recovery
  path (the aiassistant reconciler) rebuilds the job from the request and never
  re-derives the key from the owner's current profile: an owner who adds a
  personal key afterwards cannot make the admin-granted review bill their own
  OpenAI account.

Eligibility is decided from the request history (issue #298): the submission's
most recent request is ``failed`` or ``expired`` and nothing is pending. A
submission with no request at all predates request records, and keeps the old
rule based on its batch job row.

The spent terminal ``arena_ai_batch_jobs`` row, when there is one, is left alone. The aiassistant
dequeue loop deletes it and stages a fresh one, which is what makes a requeue
work at all given the table's UNIQUE constraint on ``submission_id``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.services.ai_review_request_service import create_review_request, submission_fields
from arena.services.user_ai_credit_service import consume_ai_credit, top_up_ai_credits
from shared.db_schema.arena import arena_ai_batch_jobs, arena_ai_review_requests
from shared.db_schema.arena.arena_submissions import arena_submission_ai_reviews, arena_submissions
from shared.enumerations import (
    ArenaAIBatchJobStatus,
    ArenaAIKeySource,
    ArenaAIRequestOrigin,
    ArenaAIRequestStatus,
    ArenaAIReviewMode,
)
from shared.queue_schema import ArenaAIReviewJob
from shared.services.arena_account_lifecycle import lock_arena_submission

__all__ = [
    "AdminAIRequeueOutcome",
    "AdminAIRequeueResult",
    "get_requeueable_statuses",
    "requeue_failed_ai_review",
]

_REQUEUEABLE_BATCH_STATUSES: frozenset[str] = frozenset(
    (ArenaAIBatchJobStatus.FAILED.value, ArenaAIBatchJobStatus.EXPIRED.value)
)
"""Deliberately narrower than ``ARENA_AI_BATCH_JOB_TERMINAL_STATUSES``.

``completed`` means the review landed, and ``cancelled`` was an operator's
decision to stop; neither is something an administrator should silently retry.
"""


_REQUEUEABLE_REQUEST_STATUSES: frozenset[str] = frozenset(
    (ArenaAIRequestStatus.FAILED.value, ArenaAIRequestStatus.EXPIRED.value)
)


async def get_requeueable_statuses(session: AsyncSession, submission_ids: set[str]) -> dict[str, str]:
    """Return the failure status of each submission an admin may requeue.

    A submission with request records is requeueable when its newest request is
    ``failed``/``expired``; one without any request falls back to its batch job's
    ``failed``/``expired`` status (history from before request records). This is
    the single predicate the dashboard button and the service share; pending
    state and an existing review are checked by the service under a lock.

    Args:
        session: Active database session.
        submission_ids: Submission identifiers to evaluate.

    Returns:
        Mapping submission id to the failure status; ineligible ones are absent.
    """
    if not submission_ids:
        return {}
    newest: dict[str, str] = {}
    rows = (
        await session.execute(
            select(
                arena_ai_review_requests.c.submission_id,
                arena_ai_review_requests.c.status,
            )
            .where(arena_ai_review_requests.c.submission_id.in_(submission_ids))
            .order_by(arena_ai_review_requests.c.created_at.desc(), arena_ai_review_requests.c.id.desc())
        )
    ).all()
    for sid, status in rows:
        newest.setdefault(str(sid), str(status))
    result = {sid: st for sid, st in newest.items() if st in _REQUEUEABLE_REQUEST_STATUSES}
    legacy_ids = submission_ids - set(newest)
    if legacy_ids:
        batch_rows = (
            await session.execute(
                select(arena_ai_batch_jobs.c.submission_id, arena_ai_batch_jobs.c.local_status).where(
                    arena_ai_batch_jobs.c.submission_id.in_(legacy_ids)
                )
            )
        ).all()
        result.update({str(sid): str(st) for sid, st in batch_rows if str(st) in _REQUEUEABLE_BATCH_STATUSES})
    return result


class AdminAIRequeueOutcome(StrEnum):
    """What one admin requeue attempt did."""

    NOT_FOUND = "not_found"
    """No such submission."""
    OWNER_MISSING = "owner_missing"
    """The submission exists but its owner row does not."""
    COMPLETED = "completed"
    """A review already exists; nothing to retry."""
    PENDING = "pending"
    """Already flagged; a request is in flight."""
    NOT_FAILED = "not_failed"
    """The newest request (or, for old history, the batch job) is not ``failed``/``expired``."""
    CREDIT_FAILED = "credit_failed"
    """The credit grant or consumption did not take."""
    REQUEUED = "requeued"
    """Credit granted and consumed, flag set; the caller must commit and push."""


@dataclass(frozen=True, slots=True)
class AdminAIRequeueResult:
    """The outcome plus everything the route needs for its audit row.

    The owner id and previous status are returned rather than looked up again by
    the caller: the owner is the grant beneficiary and is otherwise invisible in
    an audit row whose actor is the administrator, and the previous status is
    the eligibility evidence, which the aiassistant worker destroys when it
    deletes the spent batch row. The id rather than the email, so the audit
    trail stays stable and does not copy account contact data into a second
    retention surface.
    """

    outcome: AdminAIRequeueOutcome
    job: ArenaAIReviewJob | None = None
    owner_id: str | None = None
    previous_batch_status: str | None = None


def _owner_lookup(user_id: str):  # type: ignore[no-untyped-def]
    """Load the owner for the credit mutation.

    Takes no lock of its own: :func:`lock_arena_submission` has already locked
    this account. ``populate_existing`` refreshes any identity-map copy so the
    balance arithmetic starts from the locked row's value.
    """
    return select(ArenaUser).where(ArenaUser.id == user_id).execution_options(populate_existing=True)


async def requeue_failed_ai_review(
    session: AsyncSession,
    *,
    submission_id: str,
    admin_id: str,
) -> AdminAIRequeueResult:
    """Put one failed or expired AI review back on the queue, at no net cost.

    Creates a new ``batch`` request, grants the submission owner one
    administrator-attributed credit and immediately consumes it, so the owner's
    balance is unchanged and the retry appears on the AI usage page as its own
    consumption row, whatever the mode of the request that failed.

    Every eligibility predicate is re-checked here under a row lock: the button
    the administrator clicked is not authorization.

    The caller owns the transaction. On :attr:`AdminAIRequeueOutcome.REQUEUED`
    it must commit and only then publish ``result.job`` -- a crash between the
    two leaves a flagged row, which is recoverable, whereas publishing first
    would risk losing the charge.

    Args:
        session: Active database session; flushed but never committed here.
        submission_id: UUID of the ``arena_submissions`` row.
        admin_id: Administrator recorded on the credit top-up.

    Returns:
        The outcome, plus the job and audit metadata when it is ``REQUEUED``.
    """
    # Owner first, then submission: the order shared/services/arena_account_lifecycle
    # imposes on every writer. Inverting it deadlocks against account deletion.
    if not await lock_arena_submission(session, submission_id):
        return AdminAIRequeueResult(AdminAIRequeueOutcome.NOT_FOUND)
    row = (await session.execute(submission_fields(submission_id))).one_or_none()
    if row is None:
        return AdminAIRequeueResult(AdminAIRequeueOutcome.NOT_FOUND)

    review_exists = (
        await session.scalar(
            select(arena_submission_ai_reviews.c.submission_id).where(
                arena_submission_ai_reviews.c.submission_id == submission_id
            )
        )
    ) is not None
    if review_exists:
        return AdminAIRequeueResult(AdminAIRequeueOutcome.COMPLETED)

    if row[3]:  # submit_to_ai: a request is already in flight
        return AdminAIRequeueResult(AdminAIRequeueOutcome.PENDING)

    previous = (await get_requeueable_statuses(session, {submission_id})).get(submission_id)
    if previous is None:
        return AdminAIRequeueResult(AdminAIRequeueOutcome.NOT_FAILED)
    batch_status = previous

    owner = (await session.execute(_owner_lookup(row[0]))).scalar_one_or_none()
    if owner is None:
        return AdminAIRequeueResult(AdminAIRequeueOutcome.OWNER_MISSING)

    request_id = await create_review_request(
        session,
        submission_id=submission_id,
        user_id=owner.id,
        mode=ArenaAIReviewMode.BATCH,
        key_source=ArenaAIKeySource.PLATFORM,
        credits_charged=1,
        origin=ArenaAIRequestOrigin.ADMIN_REQUEUE,
    )
    granted = await top_up_ai_credits(owner, 1, session, admin_id=admin_id, request_id=request_id)
    consumed = await consume_ai_credit(owner, session, submission_id=submission_id, request_id=request_id)
    if not granted or not consumed:
        return AdminAIRequeueResult(
            AdminAIRequeueOutcome.CREDIT_FAILED,
            owner_id=owner.id,
            previous_batch_status=batch_status,
        )

    await session.execute(
        update(arena_submissions).where(arena_submissions.c.id == submission_id).values(submit_to_ai=True)
    )
    await session.flush()

    job = ArenaAIReviewJob(
        submission_id=submission_id,
        user_id=row[0],
        problem_id=row[1],
        language_id=row[2],
        request_id=request_id,
        use_platform_key=True,
    )
    return AdminAIRequeueResult(
        AdminAIRequeueOutcome.REQUEUED,
        job=job,
        owner_id=owner.id,
        previous_batch_status=batch_status,
    )
