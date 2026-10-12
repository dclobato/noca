#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Publication of permanent notices on a class board.

A published notice cannot be edited, deleted or retracted by anyone, the Arena
admin included: this module offers no function that updates or removes one, and
no route does either. A mistake is corrected by publishing another notice, which
is why the publisher must confirm the permanence and the backend refuses a
publication without that confirmation.

Publication is one transaction owned by the caller: the notice, one recipient
row per active member and, when the email option is chosen, one outbox row per
addressee are written together, under the class lock that also orders
enrolments and removals (see ``arena_class_board_recipient_service``). The
window between publications with email is checked under that lock, and every
message is rendered before the first insert, so a refusal writes nothing.
:func:`publish_class_announcement` never commits; dispatch of the emails starts
only after the caller commits (``class_notice_email_dispatcher``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import arena_class_board_email_outbox_service, arena_class_board_recipient_service
from arena.services.arena_class_board_email_outbox_service import ClassEmailIntervalError, ClassNoticeEmail
from arena.services.arena_class_board_query_service import ClassAnnouncementRow
from arena.services.arena_class_service import (
    ArenaClassNotFoundError,
    ArenaClassValidationError,
    _assert_teacher_or_admin,
)
from shared.db_schema.arena import arena_class_announcements, arena_classes
from shared.enumerations import ArenaRole
from shared.problem_statement_markdown import validate_md_content

#: Width of ``arena_class_announcements.title``.
TITLE_MAX_LENGTH = 256

#: Statement the publisher must confirm; shown by the form and quoted on refusal.
PERMANENCE_STATEMENT = "This notice is permanent and cannot be edited or deleted."


@dataclass(frozen=True, slots=True)
class PublishedClassAnnouncement:
    """Outcome of a publication, still uncommitted.

    Attributes:
        announcement: The stored notice.
        recipient_ids: Users the notice was addressed to: the members active at
            the moment of publication.
    """

    announcement: ClassAnnouncementRow
    recipient_ids: tuple[str, ...]


def _validate(title: str, body: str, *, permanence_confirmed: bool) -> tuple[str, str]:
    """Validate the authored fields and the permanence confirmation.

    Raises:
        ArenaClassValidationError: With every user-facing message joined by a space.
    """
    clean_title = title.strip()
    clean_body = body.strip()
    errors: list[str] = []
    if not clean_title:
        errors.append("Title is required.")
    elif len(clean_title) > TITLE_MAX_LENGTH:
        errors.append(f"Title cannot be longer than {TITLE_MAX_LENGTH} characters.")
    if not clean_body:
        errors.append("Body is required.")
    else:
        errors.extend(validate_md_content(clean_body, allow_links=True))
    if not permanence_confirmed:
        errors.append("Confirm that the notice is permanent before publishing it.")
    if errors:
        raise ArenaClassValidationError(" ".join(errors))
    return clean_title, clean_body


async def publish_class_announcement(
    session: AsyncSession,
    *,
    actor_id: str,
    actor_role: ArenaRole,
    actor_label: str,
    class_id: str,
    title: str,
    body: str,
    permanence_confirmed: bool,
    required: bool = False,
    email: ClassNoticeEmail | None = None,
) -> PublishedClassAnnouncement:
    """Publish a notice to a class and address it to its active members.

    Only the current teacher of the class or an Arena admin may publish, and
    they may do so after the class has finished. The teacher is read after the
    class lock is granted, so a teacher transfer that already committed refuses
    the former teacher. With ``email`` the notice is also emailed to the members
    active now: an Arena admin may do so freely, a teacher at most once per
    interval in a class.

    Args:
        session: Session running the caller's transaction; never committed here.
        actor_id: Publisher's id, stored as an opaque reference.
        actor_role: Publisher's role.
        actor_label: Publisher's display name, snapshotted into the notice.
        class_id: Class the notice is published to.
        title: Notice title.
        body: Markdown body (links allowed; HTML and images refused).
        permanence_confirmed: Whether the publisher confirmed the notice is permanent.
        required: Whether recipients must acknowledge the notice.
        email: Email option of the publication, or ``None`` for no email.

    Returns:
        PublishedClassAnnouncement: The stored notice and its audience.

    Raises:
        ArenaClassNotFoundError: When the class does not exist.
        ArenaClassPermissionError: When the actor is neither the class teacher nor an admin.
        ClassEmailIntervalError: When a teacher publishes with email before the interval elapsed.
        ArenaClassValidationError: When the content is invalid, permanence was not confirmed, or
            the content cannot be rendered as an email.
    """
    await arena_class_board_recipient_service.lock_class_board(session, class_id)
    teacher_id = await session.scalar(select(arena_classes.c.teacher_id).where(arena_classes.c.id == class_id))
    if teacher_id is None:
        raise ArenaClassNotFoundError("Class does not exist.")
    _assert_teacher_or_admin(teacher_id=teacher_id, actor_id=actor_id, actor_role=actor_role)
    clean_title, clean_body = _validate(title, body, permanence_confirmed=permanence_confirmed)
    published_at = datetime.now(UTC)
    if email is not None and actor_role != ArenaRole.ARENA_ADMIN:
        allowed_at = await arena_class_board_email_outbox_service.next_email_slot(
            session,
            class_id=class_id,
            publisher_id=actor_id,
            interval_seconds=email.interval_seconds,
            now=published_at,
        )
        if allowed_at is not None:
            raise ClassEmailIntervalError(allowed_at)

    recipient_ids = await arena_class_board_recipient_service.resolve_publication_audience(session, class_id)
    announcement_id = str(uuid.uuid4())
    messages = []
    if email is not None:
        addressees = await arena_class_board_email_outbox_service.load_addressees(session, recipient_ids)
        messages = arena_class_board_email_outbox_service.render_notice_emails(
            email=email,
            announcement_id=announcement_id,
            title=clean_title,
            body=clean_body,
            addressees=addressees,
        )

    announcement = ClassAnnouncementRow(
        id=announcement_id,
        class_id=class_id,
        title=clean_title,
        body=clean_body,
        required=required,
        email_requested=email is not None,
        published_by_id=actor_id,
        published_by_label=actor_label,
        published_at=published_at,
    )
    await session.execute(
        insert(arena_class_announcements).values(
            id=announcement.id,
            class_id=announcement.class_id,
            title=announcement.title,
            body=announcement.body,
            required=announcement.required,
            email_requested=announcement.email_requested,
            published_by_id=announcement.published_by_id,
            published_by_label=announcement.published_by_label,
            published_at=announcement.published_at,
        )
    )
    await arena_class_board_recipient_service.materialize_for_publication(
        session,
        announcement_id=announcement.id,
        class_id=class_id,
        required=required,
        added_at=announcement.published_at,
        recipient_ids=recipient_ids,
    )
    if email is not None:
        await arena_class_board_email_outbox_service.insert_outbox_rows(
            session,
            announcement_id=announcement.id,
            class_id=class_id,
            messages=messages,
            now=published_at,
            job_ttl_seconds=email.job_ttl_seconds,
        )
    return PublishedClassAnnouncement(announcement=announcement, recipient_ids=tuple(recipient_ids))
