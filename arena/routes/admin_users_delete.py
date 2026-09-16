#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Password-confirmed Arena account deletion and post-commit cleanup."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.admin import require_arena_admin
from arena.models.arena_users import ArenaUser
from arena.routes.admin_user_route_support import NavState, _build_nav_params, _redirect, confirm_admin_password
from arena.routes.presence import ARENA_PRESENCE_DOMAIN
from arena.services.account_deletion_notification_service import send_account_deletion_notifications
from arena.services.admin_user_deletion_service import AccountDeletionResult, AccountNotFoundError, delete_account
from arena.services.admin_user_transfer_service import AccountDeletionError
from shared.services.admin_audit import record_admin_action
from shared.services.auth_lockout_admin import unlock_account_hashes
from shared.services.user_presence import mark_user_offline
from shared.services.valkey_service.constants import (
    QUEUE_AI_REVIEW_INFLIGHT_KEY,
    QUEUE_AI_REVIEW_INFLIGHT_TIMES_KEY,
    QUEUE_AI_REVIEW_JOB_HASH_PREFIX,
    QUEUE_AI_REVIEW_PENDING_KEY,
    QUEUE_INFLIGHT_KEY,
    QUEUE_INFLIGHT_TIMES_KEY,
    QUEUE_JOB_HASH_PREFIX,
    QUEUE_JUDGE_LOCK_PREFIX,
    QUEUE_PENDING_KEY,
    QUEUE_PRIORITY_KEY,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["arena-admin"])

_CLEAN_AI_JOB_SCRIPT = """
redis.call('LREM', KEYS[1], 0, ARGV[1])
redis.call('LREM', KEYS[2], 0, ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
redis.call('DEL', KEYS[4])
local residual = redis.call('EXISTS', KEYS[4])
if redis.call('LPOS', KEYS[1], ARGV[1]) then residual = residual + 1 end
if redis.call('LPOS', KEYS[2], ARGV[1]) then residual = residual + 1 end
if redis.call('ZSCORE', KEYS[3], ARGV[1]) then residual = residual + 1 end
return residual
"""

_CLEAN_JUDGE_JOB_SCRIPT = """
redis.call('LREM', KEYS[1], 0, ARGV[1])
redis.call('LREM', KEYS[2], 0, ARGV[1])
redis.call('LREM', KEYS[3], 0, ARGV[1])
redis.call('ZREM', KEYS[4], ARGV[1])
redis.call('DEL', KEYS[5])
redis.call('DEL', KEYS[6])
local residual = redis.call('EXISTS', KEYS[5]) + redis.call('EXISTS', KEYS[6])
if redis.call('LPOS', KEYS[1], ARGV[1]) then residual = residual + 1 end
if redis.call('LPOS', KEYS[2], ARGV[1]) then residual = residual + 1 end
if redis.call('LPOS', KEYS[3], ARGV[1]) then residual = residual + 1 end
if redis.call('ZSCORE', KEYS[4], ARGV[1]) then residual = residual + 1 end
return residual
"""


def _profile_redirect(request: Request, user_id: str, nav: NavState) -> RedirectResponse:
    """Return to Personal & Security while retaining list navigation state."""
    params = _build_nav_params(nav)
    params["tab"] = "personal-security"
    return _redirect(str(request.url_for("arena_admin_user_profile", user_id=user_id)), params)


async def _cleanup_runtime_state(request: Request, result: AccountDeletionResult) -> bool:
    """Best-effort removal of presence, queue jobs, and account lockout keys."""
    runtime = getattr(request.app.state, "valkey_runtime", None)
    if runtime is None:
        return False
    successful = True
    try:
        await mark_user_offline(runtime, domain=ARENA_PRESENCE_DOMAIN, user_id=result.user_id)
        for submission_id in result.submission_ids:
            residual = await runtime.eval(
                _CLEAN_AI_JOB_SCRIPT,
                4,
                QUEUE_AI_REVIEW_PENDING_KEY,
                QUEUE_AI_REVIEW_INFLIGHT_KEY,
                QUEUE_AI_REVIEW_INFLIGHT_TIMES_KEY,
                f"{QUEUE_AI_REVIEW_JOB_HASH_PREFIX}:{submission_id}",
                submission_id,
            )
            successful = residual == 0 and successful
        for judgment_id in result.judgment_ids:
            residual = await runtime.eval(
                _CLEAN_JUDGE_JOB_SCRIPT,
                6,
                QUEUE_PENDING_KEY,
                QUEUE_PRIORITY_KEY,
                QUEUE_INFLIGHT_KEY,
                QUEUE_INFLIGHT_TIMES_KEY,
                f"{QUEUE_JOB_HASH_PREFIX}:{judgment_id}",
                f"{QUEUE_JUDGE_LOCK_PREFIX}:{judgment_id}",
                judgment_id,
            )
            successful = residual == 0 and successful
        await unlock_account_hashes(runtime, modules=("arena",), identifier_hashes=result.throttle_hashes)
    except Exception:
        logger.exception("Account %s was deleted but runtime cleanup was incomplete", result.user_id)
        successful = False
    return successful


@router.post("/users/{user_id}/delete", name="arena_admin_user_delete")
async def admin_user_delete(
    request: Request,
    user_id: str,
    flash: FlashDep,
    nav: Annotated[NavState, Depends()],
    confirm_password: Annotated[str, Form()],
    replacement_problem_owner_id: Annotated[str, Form()] = "",
    replacement_class_teacher_id: Annotated[str, Form()] = "",
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Permanently erase a non-admin account after password confirmation."""
    failure = _profile_redirect(request, user_id, nav)
    if user_id == admin.id:
        flash("You cannot delete your own account.", FlashCategory.DANGER)
        return failure
    blocked = await confirm_admin_password(
        request, session, flash, admin=admin, password=confirm_password, failure_response=failure
    )
    if blocked is not None:
        return blocked
    admin_id = admin.id
    admin_email = admin.email_normalizado
    try:
        result = await delete_account(
            session,
            admin_id=admin_id,
            user_id=user_id,
            problem_owner_id=replacement_problem_owner_id or None,
            class_teacher_id=replacement_class_teacher_id or None,
        )
        await record_admin_action(
            session,
            request,
            module="arena",
            actor_user_id=admin_id,
            actor_label=admin_email,
            action="delete_account",
            target_type="arena_user",
            target_id=user_id,
            detail=(f"username={result.username}; problems={len(result.problem_ids)}; classes={len(result.class_ids)}"),
            severity="warning",
        )
        await session.commit()
    except AccountNotFoundError:
        await session.rollback()
        flash("User not found.", FlashCategory.WARNING)
        return _redirect(str(request.url_for("arena_admin_user_list")), _build_nav_params(nav))
    except AccountDeletionError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.DANGER)
        return failure

    delivery = await send_account_deletion_notifications(result, request.app.state.email_service, admin_id=admin_id)
    cleanup_ok = await _cleanup_runtime_state(request, result)
    flash(f"Account {result.username} was permanently deleted.", FlashCategory.SUCCESS)
    if delivery.accepted != delivery.attempted:
        flash(
            "Deletion completed, but "
            f"{delivery.attempted - delivery.accepted} notification email(s) could not be queued.",
            FlashCategory.WARNING,
        )
    if not cleanup_ok:
        flash(
            "Deletion completed, but some temporary queue or lockout entries remain for workers or TTL cleanup.",
            FlashCategory.WARNING,
        )
    return _redirect(str(request.url_for("arena_admin_user_list")), _build_nav_params(nav))
