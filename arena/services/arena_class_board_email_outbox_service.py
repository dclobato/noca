#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Email outbox of class notices: the publication side (issue #294).

A notice published with the email option leaves one outbox row per addressee,
written in the same transaction as the notice and its recipients. This module
owns what happens inside that transaction -- the publication window, rendering
every message once, and inserting the rows -- plus the state vocabulary shared
with the dispatcher (``class_notice_email_dispatcher``). Nothing here commits and
nothing here talks to Valkey: dispatch only ever starts after the commit.

**Publication window.** Two notices published with the email option by the same
teacher in the same class must be at least ``interval`` seconds apart. The
window is not stored: it is derived from ``arena_class_announcements`` under the
class lock the publication already holds, so reading it and inserting the next
notice are one atomic step, it rolls back with the transaction, and nothing that
happens to a delivery (failure, retry, expiry) can release or renew it. An
``arena_admin`` is exempt. Notices without email never count.

**Recovery deadline.** ``recover_until`` is fixed at insertion as
``created_at + min(job ttl, RECOVERY_CAP_SECONDS)``. The dispatcher never
enqueues after it. The shared queue remembers every job id in ``mail:state:<id>``
for at least ``MAIL_STATE_GRACE_SECONDS`` after the first enqueue, and the cap
is half of that, so while enqueuing is still allowed any earlier enqueue of the
same row is still remembered and a repeat is a deduplicated no-op.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.email_templates import render_email
from arena.services.arena_class_service import ArenaClassValidationError
from shared.db_schema.arena import (
    arena_class_announcement_email_outbox,
    arena_class_announcements,
    arena_users,
)
from shared.services.email_templates import EmailTemplateError
from shared.services.valkey_service.mail_queue import MAIL_STATE_GRACE_SECONDS

#: Template key of the notice email in the Arena catalogue.
TEMPLATE_KEY = "class_announcement_published"

#: Longest recovery window of one row; half of the shared queue's state grace.
RECOVERY_CAP_SECONDS = MAIL_STATE_GRACE_SECONDS // 2


class OutboxState(StrEnum):
    """Dispatch state of one outbox row. Terminal states are final.

    ``ENQUEUED`` means the shared queue accepted the job, never that the
    message was delivered. ``LOST`` and ``DISPATCH_EXPIRED`` both mean the
    outcome could not be confirmed; the message is never sent again.
    """

    SCHEDULED = "scheduled"
    CLAIMED = "claimed"
    ENQUEUED = "enqueued"
    DELIVERED = "delivered"
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXHAUSTED = "exhausted"
    DISCARDED = "discarded"
    DISPATCH_EXPIRED = "dispatch_expired"
    LOST = "lost"

    @property
    def is_terminal(self) -> bool:
        """Whether no further transition can happen."""
        return self not in {OutboxState.SCHEDULED, OutboxState.CLAIMED, OutboxState.ENQUEUED}


TERMINAL_STATES = tuple(state.value for state in OutboxState if state.is_terminal)


class ClassEmailIntervalError(ArenaClassValidationError):
    """Raised when a teacher publishes with email before the interval elapsed.

    Attributes:
        next_allowed_at: First instant a publication with email is accepted.
    """

    def __init__(self, next_allowed_at: datetime) -> None:
        super().__init__(
            "A notice with email was already published in this class recently. "
            f"Publish with email again after {next_allowed_at:%Y-%m-%d %H:%M} UTC, or publish without email now."
        )
        self.next_allowed_at = next_allowed_at


@dataclass(frozen=True, slots=True)
class ClassNoticeEmail:
    """What the publication needs to know to send a notice by email.

    Attributes:
        interval_seconds: Minimum seconds between two publications with email by one teacher.
        class_name: Class name shown in the message.
        notice_url_for: Builds the absolute URL of a notice's detail page from its id.
        job_ttl_seconds: Configured mail-queue job TTL, which bounds the recovery window.
    """

    interval_seconds: int
    class_name: str
    notice_url_for: Callable[[str], str]
    job_ttl_seconds: int


@dataclass(frozen=True, slots=True)
class Addressee:
    """One recipient with an address, as read at publication time."""

    user_id: str
    email: str
    name: str


def job_id_for(announcement_id: str, user_id: str) -> str:
    """Return the stable mail-queue job id of one (notice, user) pair."""
    return f"class-notice:{announcement_id}:{user_id}"


async def next_email_slot(
    session: AsyncSession, *, class_id: str, publisher_id: str, interval_seconds: int, now: datetime
) -> datetime | None:
    """Return when the publisher may next publish with email, or ``None`` if now.

    The caller holds the class lock, so the answer cannot change before the
    caller's own insert.

    Args:
        session: Session running the publication transaction.
        class_id: Class being published to.
        publisher_id: Publishing user.
        interval_seconds: Configured interval.
        now: The publication instant.

    Returns:
        datetime | None: First allowed instant when it lies in the future.
    """
    last = await session.scalar(
        select(func.max(arena_class_announcements.c.published_at)).where(
            arena_class_announcements.c.class_id == class_id,
            arena_class_announcements.c.published_by_id == publisher_id,
            arena_class_announcements.c.email_requested.is_(True),
        )
    )
    if last is None:
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    allowed_at = last + timedelta(seconds=interval_seconds)
    return allowed_at if allowed_at > now else None


async def load_addressees(session: AsyncSession, user_ids: Sequence[str]) -> list[Addressee]:
    """Return the given users that have an address, in id order."""
    if not user_ids:
        return []
    rows = await session.execute(
        select(arena_users.c.id, arena_users.c.email_normalizado, arena_users.c.nome)
        .where(arena_users.c.id.in_(list(user_ids)))
        .order_by(arena_users.c.id)
    )
    return [
        Addressee(user_id=row.id, email=row.email_normalizado.strip(), name=row.nome)
        for row in rows
        if row.email_normalizado and row.email_normalizado.strip()
    ]


@dataclass(frozen=True, slots=True)
class RenderedNoticeEmail:
    """A message rendered for one addressee."""

    addressee: Addressee
    subject: str
    text_body: str


def render_notice_emails(
    *, email: ClassNoticeEmail, announcement_id: str, title: str, body: str, addressees: Sequence[Addressee]
) -> list[RenderedNoticeEmail]:
    """Render the notice for every addressee, failing before anything is written.

    Args:
        email: Publication email settings.
        announcement_id: Id of the notice about to be inserted.
        title: Notice title.
        body: Notice Markdown source, sent as plain text.
        addressees: Users with an address.

    Returns:
        list[RenderedNoticeEmail]: One message per addressee.

    Raises:
        ArenaClassValidationError: When the template refuses the content (subject
            over 200 characters or with a line break, body over 16 KiB).
    """
    notice_url = email.notice_url_for(announcement_id)
    rendered: list[RenderedNoticeEmail] = []
    for addressee in addressees:
        try:
            message = render_email(
                TEMPLATE_KEY,
                student_name=addressee.name,
                class_name=email.class_name,
                title=title,
                notice_body=body,
                notice_url=notice_url,
            )
        except EmailTemplateError as exc:
            raise ArenaClassValidationError(
                "The notice is too long to be emailed or its title spans several lines: "
                f"shorten the title or the body, or publish without email. ({exc})"
            ) from exc
        rendered.append(RenderedNoticeEmail(addressee=addressee, subject=message.subject, text_body=message.body))
    return rendered


async def insert_outbox_rows(
    session: AsyncSession,
    *,
    announcement_id: str,
    class_id: str,
    messages: Sequence[RenderedNoticeEmail],
    now: datetime,
    job_ttl_seconds: int,
) -> None:
    """Insert one ``scheduled`` outbox row per rendered message.

    Args:
        session: Session running the publication transaction (never committed here).
        announcement_id: Id of the notice just inserted.
        class_id: Class of the notice; it names the mailer's sub-limiter.
        messages: Rendered messages, one per addressee.
        now: Publication instant; it is both ``created_at`` and the first attempt time.
        job_ttl_seconds: Configured mail-queue job TTL.
    """
    if not messages:
        return
    recover_until = now + timedelta(seconds=min(job_ttl_seconds, RECOVERY_CAP_SECONDS))
    await session.execute(
        insert(arena_class_announcement_email_outbox),
        [
            {
                "announcement_id": announcement_id,
                "user_id": message.addressee.user_id,
                "job_id": job_id_for(announcement_id, message.addressee.user_id),
                "rate_key": f"class:{class_id}",
                "to_email": message.addressee.email,
                "to_name": message.addressee.name,
                "subject": message.subject,
                "text_body": message.text_body,
                "state": OutboxState.SCHEDULED.value,
                "attempts": 0,
                "next_attempt_at": now,
                "recover_until": recover_until,
                "created_at": now,
            }
            for message in messages
        ],
    )


async def count_by_state(session: AsyncSession, announcement_id: str) -> dict[str, int]:
    """Return how many outbox rows of a notice are in each state.

    Args:
        session: Database session.
        announcement_id: Notice to summarize.

    Returns:
        dict[str, int]: Row count per state value; absent states are omitted.
    """
    table = arena_class_announcement_email_outbox
    rows = await session.execute(
        select(table.c.state, func.count()).where(table.c.announcement_id == announcement_id).group_by(table.c.state)
    )
    return {state: int(count) for state, count in rows}


#: Presentation groups of the outbox states, as (label, states, explanation).
EMAIL_STATUS_GROUPS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("Waiting to be queued", ("scheduled", "claimed"), "Saved with the notice; not yet handed to the mailer."),
    ("Queued for delivery", ("enqueued",), "Accepted by the mailer's queue. This is not a delivery receipt."),
    ("Accepted by the mail provider", ("delivered",), "The provider took the message; it may still bounce."),
    (
        "Not sent",
        ("rejected", "expired", "exhausted", "discarded", "dispatch_expired", "lost"),
        "Refused, out of time or attempts, dropped, or the outcome could not be confirmed. Never sent again.",
    ),
)


def summarize_email_status(counts: dict[str, int]) -> list[dict[str, object]]:
    """Group per-state counts into the rows shown to whoever manages the class.

    Args:
        counts: Result of :func:`count_by_state`.

    Returns:
        list[dict[str, object]]: One entry per group with ``label``, ``count``, ``help``
        and ``total`` (the number of emails of the notice).
    """
    total = sum(counts.values())
    return [
        {
            "label": label,
            "count": sum(counts.get(state, 0) for state in states),
            "help": explanation,
            "total": total,
        }
        for label, states, explanation in EMAIL_STATUS_GROUPS
    ]
