#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A prepared or completed failure-recovery batch: preview, confirmation, result and cancellation."""

from __future__ import annotations

import logging
from typing import cast

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep

from shared.http_params import PageNumber
from shared.queue_schema import JudgeJob
from shared.services.scoreboard_cache import invalidate_contest_result_caches
from web.dependencies import ContestContext, get_contest_context
from web.models import Contest
from web.routes.contest_admin_problem_helpers import _label
from web.services.judging_service.failure_recovery_confirm import RecoveryOutcome, confirm_recovery_batch
from web.services.judging_service.failure_recovery_prepare import (
    cancel_recovery_batch,
    ensure_can_recover,
    is_batch_author,
)
from web.services.judging_service.failure_recovery_view import load_batch_view
from web.services.judging_service.rejudge import release_review_locks
from web.services.problem_service import get_contest_problems
from web.services.user_read_rate_limit import web_user_read_rate_limit
from web.services.valkey_service import enqueue_job

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/c/{slug}/submissions/failures/batches",
    tags=["contest_failure_recovery"],
    dependencies=[Depends(web_user_read_rate_limit)],
)


def _html(response: object) -> HTMLResponse:
    return cast(HTMLResponse, response)


async def publish_recovered(request: Request, contest: Contest, outcome: RecoveryOutcome) -> bool:
    """Release review locks, enqueue the successors and invalidate caches, after the commit.

    Every step is best effort: the database already holds the recovery, and the autojudge
    reconciliation re-enqueues a ``QUEUED`` judgment missing from the queue. The jobs go to
    the normal queue so a mass recovery never outranks new submissions.

    Returns:
        ``True`` when every job was handed to the queue runtime.
    """
    runtime = request.app.state.valkey_runtime
    published = True
    try:
        await release_review_locks(runtime, contest, outcome.origin_ids)
    except Exception:
        logger.exception("Recovery batch %s committed but review locks could not be released", outcome.batch.id)
    for successor in outcome.successors:
        try:
            await enqueue_job(
                runtime,
                JudgeJob(
                    judgment_id=successor.id,
                    contest_id=str(contest.id),
                    submission_id=str(successor.submission_id),
                    is_rejudge=True,
                    requeue_count=0,
                ),
                priority=False,
            )
        except Exception:
            published = False
            logger.exception("Recovery batch %s committed but job %s was not published", outcome.batch.id, successor.id)
    try:
        await invalidate_contest_result_caches(runtime, str(contest.id))
    except Exception:
        logger.exception("Recovery batch %s committed but result caches were not invalidated", outcome.batch.id)
    return published


@router.get("/{batch_id}", response_class=HTMLResponse, name="failure_recovery_batch")
async def view(
    request: Request,
    batch_id: str,
    ctx: ContestContext = Depends(get_contest_context),
    page: PageNumber = 1,
) -> HTMLResponse:
    """Show the fixed set (preview) or the persisted result of a batch. Never changes anything."""
    ensure_can_recover(ctx.actor, ctx.contest)
    problems = await get_contest_problems(ctx.session, ctx.contest)
    labels = {p.id: f"{_label(p.ordinal)}: {p.title}" for p in problems}
    batch_view = await load_batch_view(ctx.session, ctx.contest, batch_id, labels, page=page)
    return _html(
        request.app.state.templates.TemplateResponse(
            request,
            "submissions/failure_recovery_batch.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "view": batch_view,
                "problem_labels": labels,
                "is_author": is_batch_author(batch_view.batch, ctx.actor),
            },
        )
    )


@router.post("/{batch_id}/confirm", response_class=HTMLResponse, response_model=None, name="failure_recovery_confirm")
async def confirm(
    request: Request,
    flash: FlashDep,
    batch_id: str,
    ctx: ContestContext = Depends(get_contest_context),
    reason: str = Form(""),
) -> Response:
    """Recover the batch's still-eligible judgments in one transaction, then publish them."""
    batch_url = str(request.url_for("failure_recovery_batch", slug=ctx.contest.login_slug, batch_id=batch_id))
    try:
        outcome = await confirm_recovery_batch(ctx.session, ctx.contest, ctx.actor, batch_id, reason=reason)
    except HTTPException as exc:
        if exc.status_code != 400:
            raise
        flash(str(exc.detail), FlashCategory.DANGER)
        return RedirectResponse(url=batch_url, status_code=303)
    if outcome.already_completed:
        flash("This batch was already confirmed; showing its saved result.", FlashCategory.INFO)
        return RedirectResponse(url=batch_url, status_code=303)
    await ctx.session.commit()
    published = await publish_recovered(request, ctx.contest, outcome)
    flash(
        f"Recovery registered: {outcome.batch.recovered_count} recovered, {outcome.batch.skipped_count} skipped."
        + ("" if published else " Some jobs were not queued yet; they will be recovered automatically."),
        FlashCategory.SUCCESS if published else FlashCategory.WARNING,
    )
    return RedirectResponse(url=batch_url, status_code=303)


@router.post("/{batch_id}/cancel", response_class=HTMLResponse, response_model=None, name="failure_recovery_cancel")
async def cancel(
    request: Request,
    flash: FlashDep,
    batch_id: str,
    ctx: ContestContext = Depends(get_contest_context),
) -> Response:
    """Discard an unconfirmed preview. Nothing was recovered or published."""
    cancelled = await cancel_recovery_batch(ctx.session, ctx.contest, ctx.actor, batch_id)
    await ctx.session.commit()
    if cancelled:
        flash("Recovery preview discarded.", FlashCategory.INFO)
        return RedirectResponse(
            url=str(request.url_for("failure_recovery_list", slug=ctx.contest.login_slug)), status_code=303
        )
    flash("This batch cannot be discarded.", FlashCategory.DANGER)
    return RedirectResponse(
        url=str(request.url_for("failure_recovery_batch", slug=ctx.contest.login_slug, batch_id=batch_id)),
        status_code=303,
    )
