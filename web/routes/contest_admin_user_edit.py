#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep

from shared.enumerations import RoleEnum
from shared.services.admin_audit import record_admin_action
from shared.services.contest_report_cache import invalidate_contest_report_cache
from web.dependencies import ContestAdminContext, get_contest_admin_context
from web.routes.contest_admin_user_helpers import _credentials_payload, _html, _render_download_json
from web.services.assorted_utils import slugfy
from web.services.contest_user_service import (
    build_user_export_row,
    ensure_user_edit_allowed,
    get_user_in_contest,
    list_contest_sites_for_form,
    list_users_for_export,
    remove_user,
    update_user,
    update_user_credentials,
    validate_edit_credentials_form,
    validate_edit_user_form,
)
from web.services.export_rate_limit import web_admin_export_rate_limit
from web.services.profile_service import validate_fullname, validate_new_password
from web.services.user_media_service import get_user_media

router = APIRouter(prefix="/c/{slug}/admin/users", tags=["contest_admin_users"])


@router.get("/export.json", dependencies=[Depends(web_admin_export_rate_limit)])
async def export_users(
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> Response:
    users = await list_users_for_export(ctx.session, ctx.contest)
    content = _credentials_payload(
        ctx.contest.login_slug,
        [build_user_export_row(user) for user in users],
    )
    safe_slug = slugfy(ctx.contest.login_slug)
    return _render_download_json(content, f"noca-users-{safe_slug}.json")


@router.get("/{user_id}/edit", response_class=HTMLResponse)
async def edit_user_form(
    request: Request,
    user_id: str,
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> HTMLResponse:
    templates = request.app.state.templates
    edit_user_obj = await get_user_in_contest(ctx.session, ctx.contest, user_id)
    if edit_user_obj is None:
        raise HTTPException(status_code=404)
    ensure_user_edit_allowed(ctx.actor, edit_user_obj)
    sites = await list_contest_sites_for_form(ctx.session, ctx.contest)
    user_media = await get_user_media(ctx.session, edit_user_obj.id)

    return _html(
        templates.TemplateResponse(
            request,
            "admin/users/edit.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "edit_user": edit_user_obj,
                "can_remove_photo": ctx.actor.id != edit_user_obj.id,
                "is_locked": ctx.contest.is_past,
                "sites": sites,
                "user_media": user_media,
                # Only a team can be governed by the session policy, so only a
                # team's form shows -- and therefore submits -- the control.
                "is_team": edit_user_obj.role is RoleEnum.TEAM,
            },
        )
    )


@router.post("/{user_id}/edit", response_model=None)
async def edit_user_submit(
    request: Request,
    user_id: str,
    flash: FlashDep,
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
    fullname: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    site_id: str = Form(""),
    location: str = Form(""),
    restrict_session: str = Form(""),
) -> Response:
    edit_user_obj = await get_user_in_contest(ctx.session, ctx.contest, user_id)
    if edit_user_obj is None:
        raise HTTPException(status_code=404)
    ensure_user_edit_allowed(ctx.actor, edit_user_obj)
    redirect_url = f"/c/{ctx.contest.login_slug}/admin/users/{user_id}/edit"

    # After the contest ends the profile fields stay frozen, but admins may
    # still update login credentials (email and password) to deliver or reset
    # access. Only those two fields are read on the credentials-only path.
    if ctx.contest.is_past:
        credentials_email, email_errors = validate_edit_credentials_form(email)
        if email_errors:
            for error in email_errors:
                flash(error, FlashCategory.WARNING)
            return RedirectResponse(url=redirect_url, status_code=303)
        try:
            raw_password = (password or "").strip() or None
            if raw_password:
                error_msg = validate_new_password(raw_password)
                if error_msg:
                    flash(error_msg, FlashCategory.WARNING)
                    return RedirectResponse(url=redirect_url, status_code=303)
            actual_password = await update_user_credentials(
                ctx.session,
                ctx.contest,
                edit_user_obj,
                email=credentials_email,
                password=raw_password,
            )
        except ValueError as exc:
            await ctx.session.rollback()
            flash(str(exc), FlashCategory.WARNING)
            return RedirectResponse(url=redirect_url, status_code=303)
        flash("Credentials updated successfully.", FlashCategory.SUCCESS)
        if actual_password is not None:
            flash(f"Password changed. New password: {actual_password}", FlashCategory.INFO)
        return RedirectResponse(url=redirect_url, status_code=303)

    cleaned_fullname, normalized_email, errors = validate_edit_user_form(fullname, email)
    submitted_site_id = site_id.strip() or None
    submitted_location = location.strip()[:16] or None

    if errors:
        for error in errors:
            flash(error, FlashCategory.WARNING)
        return RedirectResponse(url=redirect_url, status_code=303)

    try:
        raw_password = (password or "").strip() or None
        if raw_password:
            error_msg = validate_new_password(raw_password)
            if error_msg:
                flash(error_msg, FlashCategory.WARNING)
                return RedirectResponse(url=redirect_url, status_code=303)
        actual_password = await update_user(
            ctx.session,
            ctx.contest,
            edit_user_obj,
            fullname=validate_fullname(cleaned_fullname),
            actor=ctx.actor,
            # The form cannot change the role: keep the locked row's, so a concurrent
            # role change is never written back from this request's stale copy (#391).
            role=None,
            password=raw_password,
            email=normalized_email,
            site_id=submitted_site_id,
            location=submitted_location,
            # Only teams carry the control, so only for a team does an absent
            # checkbox mean "permissive"; for anyone else it means the form
            # never asked, and the stored flag is left where it is. The team check
            # runs on the locked row.
            allow_concurrent_login=not restrict_session,
            session_policy_for_teams_only=True,
        )
    except HTTPException as exc:
        flash(str(exc.detail), FlashCategory.WARNING)
        return RedirectResponse(url=redirect_url, status_code=303)
    except ValueError as exc:
        await ctx.session.rollback()
        flash(str(exc), FlashCategory.WARNING)
        return RedirectResponse(url=redirect_url, status_code=303)
    except Exception:  # noqa: BLE001
        await ctx.session.rollback()
        flash("Could not update user. Please review the submitted data and try again.", FlashCategory.WARNING)
        return RedirectResponse(url=redirect_url, status_code=303)

    await invalidate_contest_report_cache(getattr(request.app.state, "valkey_runtime", None), str(ctx.contest.id))
    flash("User updated successfully.", FlashCategory.SUCCESS)
    if actual_password is not None:
        flash(f"Password changed. New password: {actual_password}", FlashCategory.INFO)
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/{user_id}/remove")
async def remove_user_route(
    request: Request,
    user_id: str,
    flash: FlashDep,
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> RedirectResponse:
    user_obj = await get_user_in_contest(ctx.session, ctx.contest, user_id)
    if user_obj is None:
        raise HTTPException(status_code=404)

    await remove_user(ctx.session, ctx.contest, user_obj)
    await record_admin_action(
        ctx.session,
        request,
        module="web",
        actor_user_id=ctx.actor.id,
        actor_label=ctx.actor.username,
        action="delete",
        target_type="contest_user",
        target_id=user_id,
        detail=f"contest={ctx.contest.login_slug}",
    )
    await ctx.session.commit()
    await invalidate_contest_report_cache(getattr(request.app.state, "valkey_runtime", None), str(ctx.contest.id))
    flash("User removed from contest.", FlashCategory.SUCCESS)
    return RedirectResponse(url=f"/c/{ctx.contest.login_slug}/admin/users", status_code=303)
