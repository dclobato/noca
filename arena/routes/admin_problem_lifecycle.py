#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena problem retirement, restoration, and exceptional purge routes."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import cast

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.admin import require_arena_admin, require_arena_problem_editor
from arena.models.arena_users import ArenaUser
from arena.routes.admin_problem_common import get_problem_or_403
from arena.routes.auth_throttle import (
    PASSWORD_VERIFY_ACTION,
    check_verification_throttle,
    record_verification_failure,
    reset_verification_throttle,
    throttled_response,
)
from arena.services import admin_problem_lifecycle_service as lifecycle
from arena.services.admin_problem_lifecycle_notification_service import email_affected_managers
from shared.enumerations import ArenaNotificationKind
from shared.services.admin_audit import record_admin_action
from shared.services.arena_notification_service import create_arena_notification
from shared.services.file_quarantine import FileQuarantineFinalizationError
from shared.services.problem_export_cache import SAMPLE_CASES_SUFFIX, discard_cached_export, export_cache_dir

router = APIRouter(prefix="/admin", tags=["arena-admin"])
logger = logging.getLogger(__name__)


def _utc(value: datetime) -> datetime:
    """Normalize database timestamps for comparisons in tests and PostgreSQL."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _discard_problem_caches(problem_id: str) -> None:
    if settings.PUBLIC_PROBLEM_PACK_PATH is None:
        return
    cache_dir = export_cache_dir(settings.PUBLIC_PROBLEM_PACK_PATH)
    for suffix in (None, SAMPLE_CASES_SUFFIX):
        try:
            if suffix is None:
                await discard_cached_export(cache_dir, problem_id)
            else:
                await discard_cached_export(cache_dir, problem_id, suffix=suffix)
        except OSError:
            logger.warning(
                "Could not discard an Arena problem cache after lifecycle change (problem=%s, suffix=%s)",
                problem_id,
                suffix or "public",
                exc_info=True,
            )


async def _notify_managers(
    session: AsyncSession,
    impact: lifecycle.ProblemLifecycleImpact,
    *,
    kind: ArenaNotificationKind,
    title: str,
    message: str,
    target_url: str | None,
    active_future_only: bool = False,
) -> None:
    seen: set[str] = set()
    for problem_set in impact.sets:
        if active_future_only and problem_set.deadline is not None and _utc(problem_set.deadline) < datetime.now(UTC):
            continue
        if problem_set.manager_id in seen:
            continue
        seen.add(problem_set.manager_id)
        await create_arena_notification(
            session,
            user_id=problem_set.manager_id,
            notification_kind=kind,
            title=title,
            message=message,
            target_url=target_url,
            source_ref=f"{kind.value.lower()}:{impact.problem_id}:{impact.retired_at or 'purge'}",
            context={"problem_id": impact.problem_id, "arena_number": impact.arena_number},
        )


@router.post("/problems/{problem_id}/retire", name="arena_admin_problem_retire")
async def retire_problem(
    request: Request,
    problem_id: str,
    flash: FlashDep,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Retire an owned problem while preserving assignments and history."""
    await get_problem_or_403(problem_id, current_user, session)
    try:
        impact = await lifecycle.retire_problem(session, problem_id)
        problem_url = str(request.url_for("arena_problem_detail", arena_number=impact.arena_number))
        await _notify_managers(
            session,
            impact,
            kind=ArenaNotificationKind.PROBLEM_RETIRED,
            title=f"Problem #{impact.arena_number} retired",
            message="Existing assignments remain usable, but this problem cannot be assigned to new sets.",
            target_url=problem_url,
            active_future_only=True,
        )
        await record_admin_action(
            session,
            request,
            module="arena",
            actor_user_id=current_user.id,
            actor_label=current_user.email_normalizado,
            action="retire",
            target_type="arena_problem",
            target_id=problem_id,
            detail=f"arena_number={impact.arena_number};sets={len(impact.sets)}",
        )
        await session.commit()
    except lifecycle.ProblemLifecycleConflictError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.WARNING)
        return RedirectResponse(request.url_for("arena_admin_problem_edit", problem_id=problem_id), 303)
    await _discard_problem_caches(problem_id)
    await email_affected_managers(
        impact,
        event="retired",
        problem_url=str(request.url_for("arena_problem_detail", arena_number=impact.arena_number)),
        email_service=request.app.state.email_service,
        actor_key=f"user:{current_user.id}",
        active_future_only=True,
    )
    flash(f"Problem #{impact.arena_number} retired.", FlashCategory.SUCCESS)
    return RedirectResponse(request.url_for("arena_admin_problem_edit", problem_id=problem_id), 303)


@router.post("/problems/{problem_id}/unretire", name="arena_admin_problem_unretire")
async def unretire_problem(
    request: Request,
    problem_id: str,
    flash: FlashDep,
    current_user: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Restore a retired problem to disabled draft state."""
    try:
        impact = await lifecycle.unretire_problem(session, problem_id)
        await record_admin_action(
            session,
            request,
            module="arena",
            actor_user_id=current_user.id,
            actor_label=current_user.email_normalizado,
            action="unretire",
            target_type="arena_problem",
            target_id=problem_id,
            detail=f"arena_number={impact.arena_number}",
        )
        await session.commit()
    except lifecycle.ProblemLifecycleError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.WARNING)
        return RedirectResponse(request.url_for("arena_admin_problem_list"), 303)
    await _discard_problem_caches(problem_id)
    flash(f"Problem #{impact.arena_number} restored as a disabled draft.", FlashCategory.SUCCESS)
    return RedirectResponse(request.url_for("arena_admin_problem_edit", problem_id=problem_id), 303)


@router.get(
    "/problems/{problem_id}/purge",
    response_class=HTMLResponse,
    name="arena_admin_problem_purge_preview",
)
async def purge_preview(
    request: Request,
    problem_id: str,
    current_user: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the exact impact of an exceptional permanent purge."""
    try:
        impact = await lifecycle.inspect_problem_impact(session, problem_id)
    except lifecycle.ProblemLifecycleNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Problem not found") from exc
    # TemplateResponse, not a bare get_template().render(): the flash helper is a
    # Starlette context processor, so a direct render leaves _macros.html without it.
    return cast(
        HTMLResponse,
        request.app.state.arena_templates.TemplateResponse(
            request,
            "admin/problem_purge.html",
            {"current_user": current_user, "impact": impact},
        ),
    )


@router.post("/problems/{problem_id}/purge", name="arena_admin_problem_purge")
async def purge_problem(
    request: Request,
    problem_id: str,
    flash: FlashDep,
    password: str = Form(""),
    confirmation_number: str = Form(""),
    confirmation_token: str = Form(""),
    reason: str = Form(""),
    current_user: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Permanently purge a problem after impact-aware confirmation."""
    preview_url = request.url_for("arena_admin_problem_purge_preview", problem_id=problem_id)
    try:
        impact = await lifecycle.inspect_problem_impact(session, problem_id)
    except lifecycle.ProblemLifecycleNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Problem not found") from exc
    if confirmation_number.strip() != str(impact.arena_number) or not reason.strip():
        flash("Enter the problem number and a purge reason.", FlashCategory.DANGER)
        return RedirectResponse(preview_url, 303)
    identity, retry_after = await check_verification_throttle(
        request,
        session,
        action=PASSWORD_VERIFY_ACTION,
        user=current_user,
    )
    if retry_after is not None:
        return throttled_response(request, flash, retry_after, back_route="arena_admin_problem_list")
    if not current_user.check_password(password):
        await record_verification_failure(request, session, identity, action=PASSWORD_VERIFY_ACTION, user=current_user)
        flash("Incorrect password.", FlashCategory.DANGER)
        return RedirectResponse(preview_url, 303)
    await reset_verification_throttle(request, identity)

    prepared: lifecycle.PreparedProblemRemoval | None = None
    try:
        prepared = await lifecycle.prepare_admin_purge(
            session,
            problem_id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            expected_confirmation_token=confirmation_token,
        )
        await _notify_managers(
            session,
            prepared.impact,
            kind=ArenaNotificationKind.PROBLEM_PURGED,
            title=f"Problem #{prepared.impact.arena_number} purged",
            message="The problem was permanently removed. Closed assignment history remains available.",
            target_url=None,
        )
        await record_admin_action(
            session,
            request,
            module="arena",
            actor_user_id=current_user.id,
            actor_label=current_user.email_normalizado,
            action="purge",
            target_type="arena_problem",
            target_id=problem_id,
            detail=(
                f"arena_number={prepared.impact.arena_number};reason={reason.strip()};"
                f"submissions={prepared.impact.submission_count};sets={len(prepared.impact.sets)};"
                "derived_data=next_worker_cycles;badge_reconcile=next_cycle"
            ),
            severity="warning",
        )
        await session.commit()
    except lifecycle.ProblemLifecycleConflictError as exc:
        await session.rollback()
        if prepared is not None:
            prepared.quarantine.restore()
        flash(str(exc), FlashCategory.WARNING)
        return RedirectResponse(preview_url, 303)
    except Exception:
        await session.rollback()
        if prepared is not None:
            prepared.quarantine.restore()
        raise

    cleanup_warning = False
    try:
        prepared.quarantine.discard()
    except FileQuarantineFinalizationError:
        cleanup_warning = True
        logger.exception("Problem purge left quarantined files behind")
    await _discard_problem_caches(problem_id)
    await email_affected_managers(
        prepared.impact,
        event="purged",
        problem_url=None,
        email_service=request.app.state.email_service,
        actor_key=f"user:{current_user.id}",
    )
    if cleanup_warning:
        flash("Problem purged; quarantined files require administrator cleanup.", FlashCategory.WARNING)
    else:
        flash(f"Problem #{prepared.impact.arena_number} permanently purged.", FlashCategory.SUCCESS)
    return RedirectResponse(request.url_for("arena_admin_problem_list"), 303)
