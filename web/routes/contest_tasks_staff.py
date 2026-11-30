#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep

from web.dependencies import ContestContext, ensure_allowed_role, get_contest_context
from web.models.users import User
from web.routes.contest_tasks_helpers import _HANDLE_ALLOWED, _RELEASE_ALLOWED
from web.services.task_service import (
    ContestNotRunningError,
    ForbiddenTaskActionError,
    TaskAcquisitionTimeoutError,
    TaskAlreadyAcquiredError,
    TaskAlreadyFinishedError,
    TaskLockUnavailableError,
    TaskNotAcquiredByActorError,
    acquire_task,
    can_handle_tasks,
    can_view_tasks,
    finish_task,
    get_task,
    release_task,
)

router = APIRouter(prefix="/c/{slug}/tasks", tags=["contest_tasks"])


@router.post(
    "/{task_id}/acquire",
    response_class=HTMLResponse,
    response_model=None,
    name="contest_tasks_acquire",
)
async def acquire(
    request: Request,
    flash: FlashDep,
    task_id: str,
    ctx: ContestContext = Depends(get_contest_context),
) -> Response:
    ensure_allowed_role(ctx.actor, _HANDLE_ALLOWED)
    if not can_handle_tasks(ctx.actor, ctx.contest):
        raise HTTPException(status_code=403)
    assert isinstance(ctx.actor, User)
    slug = ctx.contest.login_slug

    task = await get_task(ctx.session, ctx.contest, task_id)
    if task is None:
        flash("Task not found.", FlashCategory.DANGER)
        return RedirectResponse(url=f"/c/{slug}/tasks/", status_code=303)

    try:
        if not request.app.state.valkey_runtime.is_available:
            flash("Lock service unavailable. Possible double work/rework.", FlashCategory.WARNING)
            return RedirectResponse(url=f"/c/{slug}/tasks/?open={task_id}", status_code=303)
        await acquire_task(ctx.session, ctx.contest, ctx.actor, task, request.app.state.valkey_runtime)
        await ctx.session.commit()
        return RedirectResponse(url=f"/c/{slug}/tasks/?open={task_id}", status_code=303)
    except TaskAlreadyFinishedError as exc:
        flash(str(exc), FlashCategory.WARNING)
    except TaskAlreadyAcquiredError:
        flash("This task was just acquired by another staff member.", FlashCategory.WARNING)
    except ContestNotRunningError:
        flash("Tasks can only be acquired while the contest is running.", FlashCategory.DANGER)
    except TaskLockUnavailableError:
        flash("Lock service unavailable. Possible double work/rework.", FlashCategory.WARNING)
        return RedirectResponse(url=f"/c/{slug}/tasks/?open={task_id}", status_code=303)

    return RedirectResponse(url=f"/c/{slug}/tasks/", status_code=303)


@router.post(
    "/{task_id}/finish",
    response_class=HTMLResponse,
    response_model=None,
    name="contest_tasks_finish",
)
async def finish(
    request: Request,
    flash: FlashDep,
    task_id: str,
    ctx: ContestContext = Depends(get_contest_context),
) -> Response:
    ensure_allowed_role(ctx.actor, _HANDLE_ALLOWED)
    if not can_handle_tasks(ctx.actor, ctx.contest):
        raise HTTPException(status_code=403)
    assert isinstance(ctx.actor, User)
    slug = ctx.contest.login_slug

    task = await get_task(ctx.session, ctx.contest, task_id)
    if task is None:
        flash("Task not found.", FlashCategory.DANGER)
        return RedirectResponse(url=f"/c/{slug}/tasks/", status_code=303)

    try:
        await finish_task(ctx.session, ctx.contest, ctx.actor, task, request.app.state.valkey_runtime)
        await ctx.session.commit()
        flash(
            "Balloon delivery recorded." if task.balloon_revoked else "Task marked as finished.", FlashCategory.SUCCESS
        )
    except TaskAlreadyFinishedError as exc:
        flash(str(exc), FlashCategory.WARNING)
    except TaskNotAcquiredByActorError:
        message = (
            "Only the assigned handler can record this revoked delivery."
            if task.balloon_revoked
            else "You must hold the task lock to finish it."
        )
        flash(message, FlashCategory.DANGER)
    except TaskAcquisitionTimeoutError:
        await ctx.session.commit()
        flash(
            "Your acquisition window expired. The lock was released — you may re-acquire the task.",
            FlashCategory.WARNING,
        )
    except ContestNotRunningError:
        flash("Tasks can only be finished while the contest is running.", FlashCategory.DANGER)

    return RedirectResponse(url=f"/c/{slug}/tasks/", status_code=303)


@router.post(
    "/{task_id}/release",
    response_class=HTMLResponse,
    response_model=None,
    name="contest_tasks_release",
)
async def release(
    request: Request,
    flash: FlashDep,
    task_id: str,
    ctx: ContestContext = Depends(get_contest_context),
) -> Response:
    ensure_allowed_role(ctx.actor, _RELEASE_ALLOWED)
    if not can_view_tasks(ctx.actor, ctx.contest):
        raise HTTPException(status_code=403)
    slug = ctx.contest.login_slug

    task = await get_task(ctx.session, ctx.contest, task_id)
    if task is None:
        flash("Task not found.", FlashCategory.DANGER)
        return RedirectResponse(url=f"/c/{slug}/tasks/", status_code=303)

    try:
        if not request.app.state.valkey_runtime.is_available:
            flash("Lock service unavailable. Possible double work/rework.", FlashCategory.WARNING)
            return RedirectResponse(url=f"/c/{slug}/tasks/", status_code=303)
        await release_task(ctx.session, ctx.contest, ctx.actor, task, request.app.state.valkey_runtime)
        await ctx.session.commit()
        flash("Task lock released.", FlashCategory.INFO)
    except TaskAlreadyFinishedError:
        flash("This task has been withdrawn.", FlashCategory.WARNING)
    except TaskNotAcquiredByActorError:
        flash("You do not hold the lock on this task.", FlashCategory.DANGER)
    except ForbiddenTaskActionError:
        flash("You are not allowed to release this task.", FlashCategory.DANGER)
    except ContestNotRunningError as exc:
        flash(str(exc), FlashCategory.DANGER)

    return RedirectResponse(url=f"/c/{slug}/tasks/", status_code=303)
