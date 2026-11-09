#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena admin action that forces a fresh judgment for one submission.

Routes:
  POST /submissions/{submission_id}/force-rejudge           arena_submission_force_rejudge
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.admin import require_arena_admin
from arena.models.arena_users import ArenaUser
from arena.routes.safe_redirect import same_origin_referer_path
from arena.services import admin_submission_service
from arena.services.admin_submission_service import ArenaRejudgeInFlightError
from shared.services.valkey_service.queue_ops import enqueue_arena_submission_job

router = APIRouter()


@router.post(
    "/submissions/{submission_id}/force-rejudge",
    response_class=HTMLResponse,
    name="arena_submission_force_rejudge",
)
async def arena_submission_force_rejudge(
    submission_id: str,
    request: Request,
    flash: FlashDep,
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Force a fresh judgment for a submission (Arena admin only).

    Supersedes the active judgment and queues a new one, so a submission that
    already produced a verdict can be judged again — for instance after fixing
    test data, limits, or the judge itself. A judgment still queued or being
    judged is refused with a warning, unless it is held. See
    :func:`arena.services.admin_submission_service.force_rejudge_arena_submission`.

    Args:
        submission_id: UUID of the ``arena_submissions`` row.
        request: Current HTTP request.
        flash: Flash-message dependency for user feedback.
        admin: Authenticated Arena admin (enforced by ``require_arena_admin``).
        session: Active database session.

    Returns:
        Response: 303 redirect back to the referring page or the submission
        detail page.
    """
    try:
        job = await admin_submission_service.force_rejudge_arena_submission(session, submission_id=submission_id)
    except ArenaRejudgeInFlightError:
        await session.rollback()
        flash(
            "This submission is still being judged. Wait for the current judgment to finish "
            "before forcing a rejudgment.",
            FlashCategory.WARNING,
        )
    else:
        if job is None:
            await session.rollback()
            flash("Submission not found or has no judgment to rejudge.", FlashCategory.DANGER)
        else:
            await session.commit()
            await enqueue_arena_submission_job(request.app.state.valkey_runtime, job)
            flash("Submission queued for a fresh judgment.", FlashCategory.SUCCESS)

    redirect_url = same_origin_referer_path(
        request, fallback=str(request.url_for("arena_submission_detail", submission_id=submission_id))
    )
    return RedirectResponse(url=redirect_url, status_code=303)
