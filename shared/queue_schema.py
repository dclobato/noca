#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
shared/queue_schema.py

Pydantic models representing the data structures exchanged through Valkey.
The job queue carries lightweight judgment references only; the worker
loads the full submission payload from PostgreSQL.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from shared.services.email_models import EmailMessage


class JobKind(str):
    """Valkey hash discriminator for worker job dispatch."""

    SUBMISSION = "submission"
    ARENA_SUBMISSION = "arena_submission"
    PROFILING = "profiling"
    ARENA_AI_REVIEW = "arena_ai_review"
    CUSTOM_VALIDATOR_VALIDATION = "custom_validator_validation"
    SOLUTION_TEST = "solution_test"
    MAIL = "mail"


MAIL_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class MailJobState(StrEnum):
    """Lifecycle of an idempotent mail job, read through ``get_mail_job_state``.

    The record outlives the job hash, so a job that finished -- or whose hash
    TTL expired -- stays answerable for the deduplication horizon. ``delivered``
    means the provider accepted the message, never that the recipient got it.
    Terminal states are final: no later step overwrites one.
    """

    QUEUED = "queued"
    DEFERRED = "deferred"
    DELIVERED = "delivered"
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXHAUSTED = "exhausted"
    DISCARDED = "discarded"

    @property
    def is_terminal(self) -> bool:
        """Whether no further transition can happen."""
        return self not in {MailJobState.QUEUED, MailJobState.DEFERRED}


class MailJob(BaseModel):
    """One fully rendered outbound email, stored in Valkey at ``mail:job:<job_id>``.

    The Web and Arena HTTP processes render every email before handing it to
    the ``mailer`` worker, so the payload *is* the message: the worker has no
    templates, no database lookups, and nothing to decide beyond delivering it.
    ``enqueued_at`` lets the worker refuse a message that sat in the queue past
    its TTL -- credential emails carry generated passwords, and a stale one
    must be dropped rather than delivered late.

    Recovery mirrors the other queue jobs: a crash while the item is inflight
    lets the reaper requeue it with an incremented ``requeue_count``, and past
    the cap it is dropped as a poison pill.
    """

    job_id: str = Field(description="UUID naming this delivery attempt (the queue list item)")
    to_email: str
    to_name: str | None = None
    from_email: str | None = None
    from_name: str | None = None
    cc_email: str | None = None
    cc_name: str | None = None
    subject: str | None = None
    text_body: str | None = None
    html_body: str | None = None
    enqueued_at: float = Field(description="POSIX timestamp of the enqueue, for the TTL check")
    actor_key: str | None = Field(default=None, description="Budget key of the actor that caused the send")
    requeue_count: int = Field(default=0, description="Times this job has been requeued by the reaper")
    job_kind: str = Field(default=JobKind.MAIL, description="Worker dispatch discriminator")
    rate_key: str | None = Field(default=None, description="Sub-limiter identity, e.g. ``class:<id>``")
    idempotent: bool = Field(default=False, description="job_id was supplied by the caller and is deduplicated")

    model_config = {"frozen": True}

    @classmethod
    def from_message(
        cls,
        message: EmailMessage,
        *,
        actor_key: str | None,
        enqueued_at: float,
        job_id: str | None = None,
        rate_key: str | None = None,
    ) -> MailJob:
        """Wrap a rendered message as a queue job.

        Args:
            message: The rendered message.
            actor_key: Budget identity charged for the send, if any.
            enqueued_at: POSIX time of the first enqueue (the TTL anchor).
            job_id: Caller-supplied stable id. Enqueuing the same id again never
                creates a second logical job; ``None`` generates a fresh UUID.
            rate_key: Optional sub-limiter identity (``class:<id>``).

        Raises:
            ValueError: ``to_email`` is missing or ``job_id`` is malformed.
        """
        if message.to_email is None:
            raise ValueError("A mail job requires to_email.")
        if job_id is not None and not MAIL_JOB_ID_PATTERN.fullmatch(job_id):
            raise ValueError("job_id must be 1-128 characters of letters, digits, '_', '.', ':' or '-'.")
        return cls(
            job_id=job_id or str(uuid.uuid4()),
            rate_key=rate_key,
            idempotent=job_id is not None,
            to_email=message.to_email,
            to_name=message.to_name,
            from_email=message.from_email,
            from_name=message.from_name,
            cc_email=message.cc_email,
            cc_name=message.cc_name,
            subject=message.subject,
            text_body=message.text_body,
            html_body=message.html_body,
            enqueued_at=enqueued_at,
            actor_key=actor_key,
        )

    def to_message(self) -> EmailMessage:
        """Rebuild the provider payload the worker hands to ``EmailProvider.send``."""
        return EmailMessage(
            from_email=self.from_email,
            from_name=self.from_name,
            to_email=self.to_email,
            to_name=self.to_name,
            cc_email=self.cc_email,
            cc_name=self.cc_name,
            subject=self.subject,
            text_body=self.text_body,
            html_body=self.html_body,
            queued_at=self.enqueued_at,
            delivery_attempt=self.requeue_count + 1,
        )


class CustomValidatorValidationJob(BaseModel):
    """Compile-validation request for a staged custom validator revision."""

    validation_id: str = Field(description="Stable UUID used as the queue item ID")
    domain: Literal["contest", "arena"]
    problem_id: str
    candidate_token: str
    requeue_count: int = Field(default=0, ge=0)
    job_kind: str = Field(default=JobKind.CUSTOM_VALIDATOR_VALIDATION)

    model_config = {"frozen": True}


class JudgeJob(BaseModel):
    """
    Lightweight payload stored in Valkey at judge:job:<judgment_id>.

    Queue list items remain the raw `judgment_id` string for minimal overhead.
    The per-job hash stores queue metadata used by reaper/observability
    tooling, while the worker still loads authoritative submission/problem
    payload from PostgreSQL after dequeue.

    During rollout transitions, legacy hashes may not have `contest_id`.
    Consumers that inspect hashes must treat missing `contest_id` as unknown
    and continue safely.
    """

    judgment_id: str = Field(description="UUID of the submission_judgment record")
    contest_id: str = Field(description="UUID of the contest that owns this judgment")
    submission_id: str | None = Field(default=None, description="Optional submission UUID for traceability")
    is_rejudge: bool = Field(default=False)
    requeue_count: int = Field(default=0, description="Times this job has been requeued by the judger reaper")
    job_kind: str = Field(default=JobKind.SUBMISSION, description="Worker dispatch discriminator")

    model_config = {"frozen": True}  # jobs are immutable once enqueued


class ProfilingJob(BaseModel):
    """Lightweight payload stored in Valkey for problem profiling runs."""

    profiling_run_id: str
    contest_id: str
    problem_id: str
    language_id: str
    requeue_count: int = Field(default=0, description="Times this job has been requeued by the judger reaper")
    job_kind: str = Field(default=JobKind.PROFILING, description="Worker dispatch discriminator")

    model_config = {"frozen": True}


class SolutionTestJob(BaseModel):
    """Lightweight payload stored in Valkey for non-scoring solution-test runs.

    ``contest_id`` is required rather than optional: queue metrics bucket jobs by
    contest from the job hash, so omitting it would report every solution test
    under the unknown-contest bucket.
    """

    solution_test_run_id: str
    contest_id: str
    problem_id: str
    language_id: str
    requeue_count: int = Field(default=0, description="Times this job has been requeued by the judger reaper")
    job_kind: str = Field(default=JobKind.SOLUTION_TEST, description="Worker dispatch discriminator")

    model_config = {"frozen": True}


class ArenaSubmissionJob(BaseModel):
    """Lightweight payload stored in Valkey for Arena submission judgments."""

    judgment_id: str = Field(description="UUID of the arena_submission_judgments record")
    submission_id: str = Field(description="UUID of the arena_submissions record")
    user_id: str = Field(description="UUID of the Arena user that owns the submission")
    problem_id: str = Field(description="UUID of the Arena problem being judged")
    language_id: str = Field(description="Language key used to compile and run the submission")
    requeue_count: int = Field(default=0, description="Times this job has been requeued by the judger reaper")
    job_kind: str = Field(default=JobKind.ARENA_SUBMISSION, description="Worker dispatch discriminator")

    model_config = {"frozen": True}


class ArenaAIReviewJob(BaseModel):
    """Lightweight payload stored in Valkey for Arena AI code-review requests.

    Queue list items carry the raw ``submission_id`` string. The per-job hash
    stores queue metadata (requeue_count, job_kind) used by the reaper and
    observability tooling; the worker loads the full source code and problem
    statement from PostgreSQL after dequeue.

    Recovery semantics mirror ArenaSubmissionJob: if the worker crashes while
    the item is inflight, the reaper will increment requeue_count and push the
    submission_id back onto the pending queue.  Items that exceed
    REAPER_MAX_REQUEUE_COUNT are dropped as poison pills.
    """

    submission_id: str = Field(description="UUID of the arena_submissions record to review")
    user_id: str = Field(description="UUID of the Arena user that owns the submission")
    problem_id: str = Field(description="UUID of the Arena problem being reviewed")
    language_id: str = Field(description="Language key used in the submission (e.g. 'gcc-c17')")
    request_id: str | None = Field(
        default=None,
        description=(
            "UUID of the arena_ai_review_requests row. The queue item and hash key are the request id, so "
            "work for two requests of one submission never shares Valkey state. None for legacy jobs."
        ),
    )
    use_platform_key: bool = Field(
        default=False,
        description="Hint only; the worker reads the key origin from the request row when one exists",
    )
    requeue_count: int = Field(default=0, description="Times this job has been requeued by the reaper")
    job_kind: str = Field(default=JobKind.ARENA_AI_REVIEW, description="Worker dispatch discriminator")

    model_config = {"frozen": True}

    @property
    def queue_id(self) -> str:
        """Identifier used as the queue item and the job hash suffix.

        The request id isolates one request from another; legacy jobs fall back to
        the submission id.
        """
        return self.request_id or self.submission_id


class AIBatchTurnaroundStats(BaseModel):
    """Recent platform-key AI review turnaround statistics stored in Valkey."""

    version: Literal[1] = 1
    average_seconds: float = Field(ge=0)
    median_seconds: float = Field(ge=0)
    stddev_seconds: float = Field(ge=0)
    sample_count: int = Field(ge=1, le=100)
    updated_at: datetime

    model_config = {"frozen": True}


class VerdictEvent(BaseModel):
    """
    Published to Valkey judge:results after a judgment is finalized.

    Only final verdicts are published; autojudge outcomes that still require
    human review must not be published via this event.

    Fields
    ------
    update_kind : str | None
        Why this event was published. One of ``"autojudge"``, ``"confirmation"``,
        or ``"override"``.
    team_id : str | None
        The team that owns the submission. Populated by all publishers so the
        SSE layer can include it in live-visibility payloads.
    problem_id : str | None
        The problem being judged. Populated by all publishers for the same
        reason.
    """

    submission_id: str
    judgment_id: str
    verdict: str  # Verdict enum value
    contest_id: str | None = None
    compile_log: str | None = None
    score: float | None = None
    judge_time_ms: int | None = None
    update_kind: Literal["autojudge", "confirmation", "override"] | None = None
    team_id: str | None = None
    problem_id: str | None = None

    model_config = {"frozen": True}


class SubmissionEvent(BaseModel):
    """
    Published to Valkey ``judge:submissions`` when a team submits a new run.

    This is a low-latency *nudge* only: the animator uses it to flash the
    pending cell and trigger an authoritative ``/snapshot`` refetch. All four
    fields are required so a malformed message fails validation at parse time,
    where the subscriber's per-message guard logs and skips it. There is no
    legacy variant; every publisher populates all fields.
    """

    submission_id: str
    contest_id: str
    team_id: str
    problem_id: str

    model_config = {"frozen": True}


class ArenaVerdictEvent(BaseModel):
    """
    Published to Valkey ``arena:results`` after an Arena judgment is finalized.

    Arena has no human-review step, so every finalized Arena verdict is published.
    The payload is intentionally minimal: the Arena live feed uses it only as a
    "something changed" signal and refetches an authoritative snapshot from the
    Arena HTTP process, so no display fields are carried here.
    """

    submission_id: str
    judgment_id: str
    verdict: str  # Verdict enum value

    model_config = {"frozen": True}


class ContestQueueMetrics(BaseModel):
    """Queue counters for one contest derived from Valkey only.

    All counts reflect queue-membership at read time. If the same judgment_id
    appears in more than one queue (unusual but possible during transitions),
    it is counted once per queue it occupies.

    `unknown_contest_seen` counts queue items whose job hash had no `contest_id`
    (legacy hashes written before the field was added). It is incremented once
    per queue-membership of a legacy item, mirroring the per-queue-item counting
    used for the per-contest counts.
    """

    contest_id: str
    profiling_count: int = 0
    priority_count: int = 0
    pending_count: int = 0
    inflight_count: int = 0
    total_count: int = 0
    unknown_contest_seen: int = 0
    scanned_queue_items: int = 0
    metrics_latency_ms: float = 0.0

    model_config = {"frozen": True}


class AllContestQueueMetrics(BaseModel):
    """Multi-contest queue aggregation derived from Valkey only.

    Provides per-contest and per-queue-per-contest counts across all active
    queue items. Intended for ops tooling and monitoring dashboards.

    `unknown_contest_items` counts queue items with no `contest_id` in their
    job hash (legacy hashes from before the field was added). These are
    bucketed separately and do not appear in per-contest counts.

    Dict fields reflect queue state at read time and are not frozen because
    their values are mutable mapping types.
    """

    by_queue_and_contest: dict[str, dict[str, int]]
    by_contest_total: dict[str, int]
    total_items: int = 0
    unknown_contest_items: int = 0
    missing_ratio: float = 0.0
    metrics_latency_ms: float = 0.0
