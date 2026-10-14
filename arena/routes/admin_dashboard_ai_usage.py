#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena admin dashboard AI usage sub-page and its per-row requeue action.

Extracted from admin_dashboard.py to stay within the 300-line per-file target.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, cast

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession
from valkey.exceptions import ValkeyError

from arena.database import get_db
from arena.dependencies.admin import require_arena_admin
from arena.models.arena_users import ArenaUser
from arena.routes.admin_date_helpers import _effective_per_page, _local_midnight_to_utc, _parse_date_param
from arena.routes.safe_redirect import same_origin_referer_path
from arena.services import admin_ai_credits_service, admin_ai_requeue_service, ai_turnaround_stats_service
from arena.services.admin_ai_requeue_service import AdminAIRequeueOutcome
from arena.services.pagination_service import parse_page
from arena.services.user_timezone_service import timezone_name_for_user
from shared.services.admin_audit import record_admin_action
from shared.services.valkey_service import enqueue_arena_ai_review_job

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/dashboard", tags=["arena-admin"])

_AI_CREDITS_ALLOWED_PER_PAGE: set[int] = {10, 25, 50, 100, 500}
_AI_CREDITS_DEFAULT_PER_PAGE = 25

_REQUEUE_FAILURE_FLASHES: dict[AdminAIRequeueOutcome, tuple[str, FlashCategory]] = {
    AdminAIRequeueOutcome.NOT_FOUND: ("Submission not found.", FlashCategory.DANGER),
    AdminAIRequeueOutcome.OWNER_MISSING: ("The submission owner no longer exists.", FlashCategory.DANGER),
    AdminAIRequeueOutcome.COMPLETED: ("This submission already has an AI review.", FlashCategory.INFO),
    AdminAIRequeueOutcome.PENDING: ("This AI review is already queued.", FlashCategory.WARNING),
    AdminAIRequeueOutcome.NOT_FAILED: (
        "This AI review is not in a failed or expired state.",
        FlashCategory.DANGER,
    ),
    AdminAIRequeueOutcome.CREDIT_FAILED: ("Could not grant the AI credit for this requeue.", FlashCategory.DANGER),
}


def _html(response: Any) -> HTMLResponse:
    """Cast a template response for type-checker satisfaction."""
    return cast(HTMLResponse, response)


@router.get("/ai-usage", response_class=HTMLResponse, name="arena_admin_dashboard_ai_usage")
async def admin_dashboard_ai_usage(
    request: Request,
    page: str | None = None,
    per_page: str | None = None,
    search: str = "",
    sort_dir: str = "desc",
    date_from: str | None = None,
    date_to: str | None = None,
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the AI credits usage page showing all consumption transactions."""
    if sort_dir != "asc":
        sort_dir = "desc"
    resolved_per_page = _effective_per_page(
        per_page, allowed=_AI_CREDITS_ALLOWED_PER_PAGE, default=_AI_CREDITS_DEFAULT_PER_PAGE
    )
    resolved_page = parse_page(page)

    parsed_from = _parse_date_param(date_from)
    parsed_to = _parse_date_param(date_to)
    tz_name = timezone_name_for_user(admin)
    date_from_utc = _local_midnight_to_utc(parsed_from, tz_name) if parsed_from else None
    date_to_utc = _local_midnight_to_utc(parsed_to + timedelta(days=1), tz_name) if parsed_to else None

    transactions = await admin_ai_credits_service.list_consumption_transactions_paginated(
        session,
        page=resolved_page,
        per_page=resolved_per_page,
        search=search,
        sort_dir=sort_dir,
        date_from_utc=date_from_utc,
        date_to_utc=date_to_utc,
    )
    submission_ids = {tx.submission_id for tx in transactions.items if tx.submission_id is not None}
    turnaround_seconds = await admin_ai_credits_service.get_batch_turnaround_seconds(
        session,
        submission_ids,
    )
    batch_job_statuses = await admin_ai_credits_service.get_batch_job_statuses(
        session,
        submission_ids,
    )
    batch_job_errors = await admin_ai_credits_service.get_batch_job_errors(
        session,
        submission_ids,
    )
    refunded_submission_ids = await admin_ai_credits_service.get_refunded_submission_ids(
        session,
        submission_ids,
    )
    request_ids = {tx.request_id for tx in transactions.items if tx.request_id is not None}
    request_info = await admin_ai_credits_service.get_request_info(session, request_ids)
    refunded_request_ids = await admin_ai_credits_service.get_refunded_request_ids(session, request_ids)
    requeueable_statuses = await admin_ai_requeue_service.get_requeueable_statuses(session, submission_ids)
    ai_turnaround_stats = await ai_turnaround_stats_service.get_batch_turnaround_stats(request.app.state.valkey_runtime)
    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "admin/dashboard_ai_usage.html",
            {
                "current_user": admin,
                "transactions": transactions,
                "turnaround_seconds": turnaround_seconds,
                "batch_job_statuses": batch_job_statuses,
                "batch_job_errors": batch_job_errors,
                "refunded_submission_ids": refunded_submission_ids,
                "request_info": request_info,
                "refunded_request_ids": refunded_request_ids,
                "requeueable_statuses": requeueable_statuses,
                "ai_turnaround_stats": ai_turnaround_stats,
                "search": search,
                "sort_dir": sort_dir,
                "per_page": resolved_per_page,
                "date_from": date_from or "",
                "date_to": date_to or "",
            },
        )
    )


@router.post(
    "/ai-usage/{submission_id}/requeue",
    response_class=HTMLResponse,
    name="arena_admin_dashboard_ai_review_requeue",
)
async def admin_dashboard_ai_review_requeue(
    request: Request,
    submission_id: str,
    flash: FlashDep,
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Requeue one failed or expired AI review, granting the owner the credit."""
    redirect_url = same_origin_referer_path(request, fallback=str(request.url_for("arena_admin_dashboard_ai_usage")))
    result = await admin_ai_requeue_service.requeue_failed_ai_review(
        session, submission_id=submission_id, admin_id=admin.id
    )

    if result.outcome is not AdminAIRequeueOutcome.REQUEUED or result.job is None:
        await session.rollback()
        # .get guards the unreachable REQUEUED-without-a-job combination.
        message, category = _REQUEUE_FAILURE_FLASHES.get(
            result.outcome, ("Could not requeue this AI review.", FlashCategory.DANGER)
        )
        flash(message, category)
        return RedirectResponse(url=redirect_url, status_code=303)

    await record_admin_action(
        session,
        request,
        module="arena",
        actor_user_id=admin.id,
        actor_label=admin.email_normalizado,
        action="requeue_ai_review",
        target_type="arena_submission",
        target_id=submission_id,
        detail=(f"owner={result.owner_id} previous_status={result.previous_batch_status} credit=topup+consume"),
    )
    await session.commit()

    try:
        await enqueue_arena_ai_review_job(request.app.state.valkey_runtime, result.job)
    except ValkeyError, ConnectionError, TimeoutError, OSError:
        # The committed state is deliberately left alone. A transport error does
        # not prove the queue rejected the job -- the runtime buffers recoverable
        # failures for replay, and the push may have landed before the client lost
        # the response -- so clearing submit_to_ai here could detach an accepted
        # job from its database state and invite a second charge. Flagged but
        # unqueued is exactly the state the aiassistant reconciler recovers.
        logger.exception("Failed to publish requeued AI review job for submission %s", submission_id)
        flash(
            "AI review requeued, but the queue is unavailable; delivery will be retried automatically.",
            FlashCategory.WARNING,
        )
    else:
        logger.info(
            "Admin %s requeued the AI review for submission %s (previous_status=%s)",
            admin.email_normalizado,
            submission_id,
            result.previous_batch_status,
        )
        flash(
            "AI review requeued as a batch review. One credit was granted to the user and consumed.",
            FlashCategory.SUCCESS,
        )

    return RedirectResponse(url=redirect_url, status_code=303)
