#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Post-commit email notifications for Arena problem lifecycle changes."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from arena.email_templates import render_email
from arena.services.admin_problem_lifecycle_service import ProblemLifecycleImpact
from shared.services.email_service import EmailService

logger = logging.getLogger(__name__)


def _utc(value: datetime) -> datetime:
    """Normalize database timestamps for comparisons in tests and PostgreSQL."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def email_affected_managers(
    impact: ProblemLifecycleImpact,
    *,
    event: str,
    problem_url: str | None,
    email_service: EmailService,
    actor_key: str,
    active_future_only: bool = False,
) -> None:
    """Queue one summary email per affected manager after commit."""
    grouped: dict[str, tuple[str, str, list[str]]] = {}
    for item in impact.sets:
        if active_future_only and item.deadline is not None and _utc(item.deadline) < datetime.now(UTC):
            continue
        current = grouped.setdefault(item.manager_id, (item.manager_email, item.manager_name, []))
        current[2].append(f"- {item.class_name} / {item.set_name}")
    for email_address, manager_name, set_names in grouped.values():
        context: dict[str, object] = {
            "manager_name": manager_name,
            "arena_number": str(impact.arena_number),
            "problem_title": impact.title,
            "sets": "\n".join(set_names),
        }
        if event == "retired":
            context["problem_url"] = problem_url or ""
        try:
            rendered = render_email(f"problem_{event}", **context)
            result = await email_service.send_email(
                to_email=email_address,
                to_name=manager_name,
                subject=rendered.subject,
                text_body=rendered.body,
                actor_key=actor_key,
                tier="admin",
            )
            if not result.success:
                logger.warning("Failed to queue problem lifecycle email to %s", email_address)
        except Exception:
            logger.exception("Failed to queue problem lifecycle email to %s", email_address)
