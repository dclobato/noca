#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena teacher problem-set management routes."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user
from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_users import ArenaUser
from arena.routes.auth_throttle import (
    PASSWORD_VERIFY_ACTION,
    check_verification_throttle,
    record_verification_failure,
    reset_verification_throttle,
    throttled_response,
)
from arena.routes.class_route_guards import (
    html,
    problem_set_list_url,
    problem_set_manage_url,
    read_nav_context,
    require_problem_set_manager,
)
from arena.routes.classes_manage import legacy_tab_redirect, render_class_manage_page
from arena.services import (
    arena_batch_feedback_service,
    arena_problem_set_management_service,
    arena_problem_set_service,
    arena_problem_set_snapshot_service,
)
from arena.services.arena_problem_set_language_service import is_problem_set_closed, manage_language_context
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
    ArenaProblemSetValidationError,
    stop_problem_set_now,
    update_problem_set_details,
)
from arena.services.user_timezone_service import parse_user_datetime_local

router = APIRouter(tags=["arena-classes"])


def _parse_datetime_local(value: str, current_user: ArenaUser) -> datetime | None:
    """Parse a browser datetime-local value in the user's timezone as UTC."""
    try:
        return parse_user_datetime_local(value, current_user)
    except ValueError as exc:
        raise ArenaProblemSetValidationError(str(exc)) from exc


async def _manage_redirect(request: Request, *, class_id: str, set_id: str) -> RedirectResponse:
    """Redirect to the manage-problems page, keeping the submitted navigation context."""
    url = problem_set_manage_url(request, class_id=class_id, set_id=set_id, context=await read_nav_context(request))
    return RedirectResponse(url=url, status_code=303)


@router.get("/classes/{class_id}/problem-sets", name="arena_class_problem_set_list")
async def class_problem_set_list(
    request: Request,
    class_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Redirect the retired problem-set list to the problem-sets tab of the class.

    The URL stays alive for links already sent; it authorizes the caller exactly
    like the management page and then forwards the query string to the tab.
    """
    user_or_redirect, _class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    return legacy_tab_redirect(request, class_id=class_id, tab="problem-sets")


@router.post("/classes/{class_id}/problem-sets", name="arena_class_problem_set_create")
async def class_problem_set_create(
    request: Request,
    class_id: str,
    flash: FlashDep,
    name: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    starts_on: Annotated[str, Form()] = "",
    deadline: Annotated[str, Form()] = "",
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Create a new problem set and redirect to the manage-problems page.

    A refused creation re-renders the management page on the problem-sets tab,
    with the message and the submitted values inside the reopened modal.
    """
    user_or_redirect, class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    try:
        problem_set = await arena_problem_set_service.create_problem_set(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            class_id=class_id,
            name=name,
            description=description,
        )
        await arena_problem_set_service.set_problem_set_schedule(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=problem_set.id,
            starts_on=_parse_datetime_local(starts_on, user_or_redirect),
            deadline=_parse_datetime_local(deadline, user_or_redirect),
            now=datetime.now(UTC),
        )
        await session.commit()
    except (ArenaProblemSetNotFoundError, ArenaProblemSetPermissionError) as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except ArenaProblemSetValidationError as exc:
        await session.rollback()
        await session.refresh(user_or_redirect)
        return await render_class_manage_page(
            request,
            current_user=user_or_redirect,
            class_detail=class_detail,
            session=session,
            tab="problem-sets",
            context=await read_nav_context(request),
            problem_set_form={"name": name, "description": description, "starts_on": starts_on, "deadline": deadline},
            problem_set_error=str(exc),
        )
    flash("Problem set created.", FlashCategory.SUCCESS)
    return await _manage_redirect(request, class_id=class_id, set_id=problem_set.id)


@router.get(
    "/classes/{class_id}/problem-sets/{set_id}/problems",
    response_class=HTMLResponse,
    name="arena_class_problem_set_manage",
)
async def class_problem_set_manage(
    request: Request,
    class_id: str,
    set_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the teacher problem-set manage-problems page."""
    user_or_redirect, class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    try:
        problem_rows = await arena_problem_set_management_service.list_problem_set_problems(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
        )
        problem_set = await session.get(ArenaProblemSet, set_id)
        if problem_set is None or problem_set.class_id != class_id:
            raise HTTPException(status_code=404, detail="Problem set not found")
        non_ac_counts = await arena_batch_feedback_service.get_non_ac_counts_for_set(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
        )
    except ArenaProblemSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Problem set not found") from exc
    except ArenaProblemSetPermissionError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    templates = request.app.state.arena_templates
    nav_context = await read_nav_context(request)
    now = datetime.now(UTC)
    started = problem_set.starts_on is None or problem_set.starts_on <= now
    not_closed = problem_set.deadline is None or problem_set.deadline > now
    is_accepting = started and not_closed
    language_policy = await manage_language_context(session, set_id)
    return html(
        templates.TemplateResponse(
            request,
            "classes/problem_set_manage.html",
            {
                "current_user": user_or_redirect,
                "class_detail": class_detail,
                "problem_set": problem_set,
                "problem_rows": problem_rows,
                "non_ac_counts": non_ac_counts,
                "is_accepting": is_accepting,
                "is_closed": is_problem_set_closed(problem_set, now),
                "language_policy": language_policy,
                "back_url": problem_set_list_url(
                    request,
                    class_id=class_id,
                    context=nav_context,
                    fragment=f"set-{problem_set.id}",
                ),
                "nav_params": nav_context.params(),
                "autocomplete_url": str(
                    request.url_for("arena_class_problem_set_problem_autocomplete", class_id=class_id, set_id=set_id)
                ),
            },
        )
    )


@router.post(
    "/classes/{class_id}/problem-sets/{set_id}/problems",
    name="arena_class_problem_set_problem_add",
)
async def class_problem_set_problem_add(
    request: Request,
    class_id: str,
    set_id: str,
    flash: FlashDep,
    problem_ref: Annotated[str, Form()] = "",
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Add a problem to the current problem set."""
    user_or_redirect, _class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    form = await request.form()
    problem_refs = [str(ref) for ref in form.getlist("problem_refs")]
    refs = [ref for ref in problem_refs if ref.strip()]
    if problem_ref.strip():
        refs.append(problem_ref)
    try:
        await arena_problem_set_service.add_problems_to_set(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
            refs=refs,
            now=datetime.now(UTC),
        )
        await session.commit()
        flash("Problems added to the problem set.", FlashCategory.SUCCESS)
    except (ArenaProblemSetNotFoundError, ArenaProblemSetPermissionError) as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except ArenaProblemSetValidationError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.WARNING)
    return await _manage_redirect(request, class_id=class_id, set_id=set_id)


@router.post(
    "/classes/{class_id}/problem-sets/{set_id}/problems/{problem_id}/remove",
    name="arena_class_problem_set_problem_remove",
)
async def class_problem_set_problem_remove(
    request: Request,
    class_id: str,
    set_id: str,
    problem_id: str,
    flash: FlashDep,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Remove a problem from a problem set."""
    user_or_redirect, _class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    try:
        await arena_problem_set_service.remove_problems_from_set(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
            refs=[problem_id],
            now=datetime.now(UTC),
        )
        await session.commit()
        flash("Problem removed from the problem set.", FlashCategory.SUCCESS)
    except (ArenaProblemSetNotFoundError, ArenaProblemSetPermissionError) as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except ArenaProblemSetValidationError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.WARNING)
    return await _manage_redirect(request, class_id=class_id, set_id=set_id)


@router.post(
    "/classes/{class_id}/problem-sets/{set_id}/schedule",
    name="arena_class_problem_set_update_schedule",
)
async def class_problem_set_update_schedule(
    request: Request,
    class_id: str,
    set_id: str,
    flash: FlashDep,
    description: Annotated[str, Form()] = "",
    starts_on: Annotated[str, Form()] = "",
    deadline: Annotated[str, Form()] = "",
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Update the notes and schedule of a problem set."""
    user_or_redirect, _class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    try:
        await update_problem_set_details(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
            description=description,
            starts_on=_parse_datetime_local(starts_on, user_or_redirect) if starts_on.strip() else None,
            deadline=_parse_datetime_local(deadline, user_or_redirect) if deadline.strip() else None,
            now=datetime.now(UTC),
        )
        await session.commit()
        flash("Problem set updated.", FlashCategory.SUCCESS)
    except (ArenaProblemSetNotFoundError, ArenaProblemSetPermissionError) as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except ArenaProblemSetValidationError as exc:
        await session.rollback()
        flash(str(exc), FlashCategory.WARNING)
    return await _manage_redirect(request, class_id=class_id, set_id=set_id)


@router.post(
    "/classes/{class_id}/problem-sets/{set_id}/stop-now",
    name="arena_class_problem_set_stop_now",
)
async def class_problem_set_stop_now(
    request: Request,
    class_id: str,
    set_id: str,
    flash: FlashDep,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Set the deadline to now, immediately closing the problem set."""
    user_or_redirect, _class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    try:
        closed_at = datetime.now(UTC)
        stopped = await stop_problem_set_now(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
            now=closed_at,
        )
        await arena_problem_set_snapshot_service.snapshot_problem_set(
            session,
            set_id=stopped.id,
            now=closed_at,
        )
        await session.commit()
        flash("Problem set closed — no longer accepting submissions.", FlashCategory.SUCCESS)
    except ArenaProblemSetValidationError:
        await session.rollback()
        flash("Problem set is not currently accepting submissions.", FlashCategory.WARNING)
    except (ArenaProblemSetNotFoundError, ArenaProblemSetPermissionError) as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    return await _manage_redirect(request, class_id=class_id, set_id=set_id)


@router.post(
    "/classes/{class_id}/problem-sets/{set_id}/delete",
    name="arena_class_problem_set_delete",
)
async def class_problem_set_delete(
    request: Request,
    class_id: str,
    set_id: str,
    flash: FlashDep,
    password: Annotated[str, Form()] = "",
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a problem set after password confirmation.

    The confirmation shares the ``password_verify`` bucket with every other
    route that re-checks the account password, so this field is not an
    unthrottled oracle, and the lockout is checked before the hash so nothing
    is deleted for a locked actor holding the right password.
    """
    user_or_redirect, _class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    list_url = problem_set_list_url(request, class_id=class_id, context=await read_nav_context(request))
    identity, retry_after = await check_verification_throttle(
        request, session, action=PASSWORD_VERIFY_ACTION, user=user_or_redirect
    )
    if retry_after is not None:
        return throttled_response(
            request,
            flash,
            retry_after,
            back_url=list_url,
        )
    if not user_or_redirect.check_password(password):
        await record_verification_failure(
            request, session, identity, action=PASSWORD_VERIFY_ACTION, user=user_or_redirect
        )
        flash("Incorrect password.", FlashCategory.DANGER)
        return RedirectResponse(url=list_url, status_code=303)
    await reset_verification_throttle(request, identity)
    try:
        await arena_problem_set_service.delete_problem_set(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
        )
        await session.commit()
        flash("Problem set deleted.", FlashCategory.SUCCESS)
    except (ArenaProblemSetNotFoundError, ArenaProblemSetPermissionError) as exc:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    return RedirectResponse(url=list_url, status_code=303)
