#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Best-effort email notifications emitted after an Arena account is deleted."""

import logging
from dataclasses import dataclass

from arena.email_templates import render_email
from arena.services.admin_user_deletion_service import AccountDeletionResult
from arena.services.admin_user_transfer_service import TransferRecipient
from shared.services.email_service import EmailService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeletionNotificationOutcome:
    """Counts used to give the administrator an honest delivery result."""

    attempted: int
    accepted: int


async def send_account_deletion_notifications(
    result: AccountDeletionResult,
    email_service: EmailService,
    *,
    admin_id: str,
) -> DeletionNotificationOutcome:
    """Queue user, guardian, and transfer notices after the deletion commits."""
    messages: list[tuple[str, str | None, str, str]] = []
    deleted = render_email("account_deleted_by_admin", nome=result.name)
    messages.append((result.email, result.name, deleted.subject, deleted.body))
    if result.guardian_email and result.guardian_email.casefold() != result.email.casefold():
        guardian = render_email("minor_account_deleted_by_admin", nome=result.name)
        messages.append((result.guardian_email, None, guardian.subject, guardian.body))

    by_recipient: dict[str, TransferRecipient] = {}
    for recipient in result.recipients:
        by_recipient.setdefault(recipient.id, recipient)
    for recipient in by_recipient.values():
        problem_count = len(result.problem_ids) if recipient.id == result.problem_owner_id else 0
        class_count = len(result.class_ids) if recipient.id == result.class_teacher_id else 0
        notice = render_email(
            "account_deletion_content_transferred",
            nome=recipient.name,
            deleted_name=result.name,
            problem_count=str(problem_count),
            class_count=str(class_count),
        )
        messages.append((recipient.email, recipient.name, notice.subject, notice.body))

    accepted = 0
    for email, name, subject, body in messages:
        try:
            delivery = await email_service.send_email(
                to_email=email,
                to_name=name,
                subject=subject,
                text_body=body,
                actor_key=f"admin:{admin_id}",
                tier="admin",
            )
            accepted += int(delivery.success)
        except Exception:
            logger.exception("Could not queue account-deletion notification to %s", email)
    return DeletionNotificationOutcome(attempted=len(messages), accepted=accepted)
