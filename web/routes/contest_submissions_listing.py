#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from shared.enumerations import RoleEnum
from web.config import settings
from web.dependencies import ContestContext, ensure_allowed_role, get_contest_context
from web.routes.contest_admin_problem_helpers import _label
from web.routes.contest_submissions_checker import team_checker_feedback_ids
from web.routes.contest_submissions_helpers import (
    _ALLOWED,
    _access_blocked,
    _build_first_balloon_submission_ids,
    _build_problem_map,
    _build_reaper_requeue_map,
    _build_review_lock_context,
    _html,
    _team_submissions_are_blind,
    build_listing_filters,
)
from web.services.problem_service import get_contest_languages, get_contest_problems
from web.services.submission_service import list_submissions, normalize_submission_sort
from web.services.team_result_visibility import TeamSubmissionResult, team_submission_views
from web.services.user_read_rate_limit import web_user_read_rate_limit

router = APIRouter(
    prefix="/c/{slug}/submissions", tags=["contest_submissions"], dependencies=[Depends(web_user_read_rate_limit)]
)


@router.get("/", response_class=HTMLResponse, name="contest_submissions")
async def view(
    request: Request,
    ctx: ContestContext = Depends(get_contest_context),
    problem_id: str = "",
    filter_problem_id: Annotated[str, Query()] = "",
    filter_autojudge: Annotated[str, Query()] = "",
    filter_final_verdict: Annotated[str, Query()] = "",
    filter_judgment: Annotated[str, Query()] = "",
    filter_team_id: Annotated[str, Query()] = "",
    sort_by: Annotated[str, Query()] = "time_desc",
) -> HTMLResponse:
    templates = request.app.state.templates
    ensure_allowed_role(ctx.actor, _ALLOWED)
    access_blocked = _access_blocked(ctx.actor, ctx.contest)
    normalized_sort = normalize_submission_sort(sort_by)

    if access_blocked:
        return _html(
            templates.TemplateResponse(
                request,
                "contest/submissions.html",
                {
                    "current_user": ctx.actor,
                    "contest": ctx.contest,
                    "access_blocked": True,
                    "team_submissions_are_blind": _team_submissions_are_blind(ctx.actor, ctx.contest),
                    "problems": [],
                    "problem_map": {},
                    "languages": [],
                    "submissions": [],
                    "first_balloon_submission_ids": set(),
                    "lock_service_available": request.app.state.valkey_runtime.is_available,
                    "review_lock_map": {},
                    "reaper_requeue_map": {},
                    "preselect_problem_id": "",
                    "filter_problem_id": "",
                    "filter_autojudge": "",
                    "filter_final_verdict": "",
                    "filter_judgment": "",
                    "filter_team_id": "",
                    "filter_team_options": [],
                    "show_compile_run_cmds": settings.SHOW_COMPILE_RUN_CMDS,
                    "sort_by": normalized_sort,
                },
            )
        )

    problems = await get_contest_problems(ctx.session, ctx.contest)
    problem_map = {p.id: _label(p.ordinal) for p in problems}
    first_balloon_submission_ids: set[str] = (
        set()
        if ctx.actor.role == RoleEnum.TEAM
        else await _build_first_balloon_submission_ids(ctx.session, ctx.contest)
    )
    problem_labels = {p.id: f"{_label(p.ordinal)}: {p.title}" for p in problems}
    languages = await get_contest_languages(ctx.session, ctx.contest)
    lang_map = {lang.id: lang.name for lang in languages}
    lang_icon_map = {lang.id: lang.icon for lang in languages}
    # File-picker hint: extension derived from each language's source filename
    # (e.g. "Main.java" -> ".java"), used to filter the submit file input.
    lang_ext_map = {lang.id: PurePosixPath(lang.source_filename).suffix for lang in languages}

    listing = await build_listing_filters(
        ctx.session,
        ctx.contest,
        ctx.actor,
        problem_map,
        filter_problem_id=filter_problem_id,
        filter_autojudge=filter_autojudge,
        filter_final_verdict=filter_final_verdict,
        filter_judgment=filter_judgment,
        filter_team_id=filter_team_id,
    )

    # Build per-problem per-language limits for JS confirmation modal.
    # Structure: {problem_id: {default: {...}, language_id: {...}, ...}}
    submit_limits: dict[str, dict[str, dict[str, object]]] = {}
    for p in problems:
        entry: dict[str, dict[str, object]] = {
            "default": {
                "time_ms": p.time_limit_ms,
                "memory_kb": p.memory_limit_kb,
                "pids": p.pids_limit,
                "output_bytes": p.output_limit_in_bytes,
            }
        }
        for lim in p.language_limits:
            entry[lim.language_id] = {
                "time_ms": lim.time_limit_ms,
                "memory_kb": lim.memory_limit_kb,
                "pids": lim.pids_limit,
                "output_bytes": lim.output_limit_in_bytes,
            }
        submit_limits[p.id] = entry

    submissions = await list_submissions(
        ctx.session,
        ctx.contest,
        ctx.actor,
        normalized_sort,
        filters=listing.filters,
    )
    team_results: dict[str, TeamSubmissionResult] = {}
    checker_feedback_ids: set[str] = set()
    if ctx.actor.role == RoleEnum.TEAM:
        team_results, visible_first = await team_submission_views(ctx.session, ctx.contest, submissions)
        first_balloon_submission_ids = visible_first
        checker_feedback_ids = team_checker_feedback_ids(ctx.contest, submissions, team_results)
    lock_service_available, review_lock_map = await _build_review_lock_context(request, ctx.contest, submissions)
    reaper_requeue_map = await _build_reaper_requeue_map(ctx.session, ctx.actor, submissions)

    return _html(
        templates.TemplateResponse(
            request,
            "contest/submissions.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "access_blocked": False,
                "team_submissions_are_blind": _team_submissions_are_blind(ctx.actor, ctx.contest),
                "problems": problems,
                "problem_map": problem_map,
                "languages": languages,
                "lang_map": lang_map,
                "lang_icon_map": lang_icon_map,
                "lang_ext_map": lang_ext_map,
                "problem_labels": problem_labels,
                "submit_limits": submit_limits,
                "submissions": submissions,
                "team_results": team_results,
                "checker_feedback_ids": checker_feedback_ids,
                "first_balloon_submission_ids": first_balloon_submission_ids,
                "lock_service_available": lock_service_available,
                "review_lock_map": review_lock_map,
                "reaper_requeue_map": reaper_requeue_map,
                "preselect_problem_id": problem_id,
                "filter_problem_id": listing.filter_problem_id,
                "filter_autojudge": listing.filter_autojudge,
                "filter_final_verdict": listing.filter_final_verdict,
                "filter_judgment": listing.filter_judgment,
                "filter_team_id": listing.filter_team_id,
                "filter_team_options": listing.filter_team_options,
                "show_compile_run_cmds": settings.SHOW_COMPILE_RUN_CMDS,
                "sort_by": normalized_sort,
            },
        )
    )


@router.get("/list", response_class=HTMLResponse, name="contest_submissions_list")
async def list_partial(
    request: Request,
    ctx: ContestContext = Depends(get_contest_context),
    filter_problem_id: Annotated[str, Query()] = "",
    filter_autojudge: Annotated[str, Query()] = "",
    filter_final_verdict: Annotated[str, Query()] = "",
    filter_judgment: Annotated[str, Query()] = "",
    filter_team_id: Annotated[str, Query()] = "",
    sort_by: Annotated[str, Query()] = "time_desc",
) -> HTMLResponse:
    templates = request.app.state.templates
    ensure_allowed_role(ctx.actor, _ALLOWED)
    normalized_sort = normalize_submission_sort(sort_by)

    if _access_blocked(ctx.actor, ctx.contest):
        return _html(
            templates.TemplateResponse(
                request,
                "contest/submissions_list.html",
                {
                    "current_user": ctx.actor,
                    "contest": ctx.contest,
                    "team_submissions_are_blind": _team_submissions_are_blind(ctx.actor, ctx.contest),
                    "problem_map": {},
                    "submissions": [],
                    "first_balloon_submission_ids": set(),
                    "lock_service_available": request.app.state.valkey_runtime.is_available,
                    "review_lock_map": {},
                    "reaper_requeue_map": {},
                    "filter_problem_id": "",
                    "filter_autojudge": "",
                    "filter_final_verdict": "",
                    "filter_judgment": "",
                    "filter_team_id": "",
                    "filter_team_options": [],
                    "sort_by": normalized_sort,
                },
            )
        )

    problem_map = await _build_problem_map(ctx.session, ctx.contest)
    listing = await build_listing_filters(
        ctx.session,
        ctx.contest,
        ctx.actor,
        problem_map,
        filter_problem_id=filter_problem_id,
        filter_autojudge=filter_autojudge,
        filter_final_verdict=filter_final_verdict,
        filter_judgment=filter_judgment,
        filter_team_id=filter_team_id,
    )
    submissions = await list_submissions(
        ctx.session,
        ctx.contest,
        ctx.actor,
        normalized_sort,
        filters=listing.filters,
    )
    first_balloon_submission_ids: set[str] = (
        set()
        if ctx.actor.role == RoleEnum.TEAM
        else await _build_first_balloon_submission_ids(ctx.session, ctx.contest)
    )
    team_results: dict[str, TeamSubmissionResult] = {}
    checker_feedback_ids: set[str] = set()
    if ctx.actor.role == RoleEnum.TEAM:
        team_results, visible_first = await team_submission_views(ctx.session, ctx.contest, submissions)
        first_balloon_submission_ids = visible_first
        checker_feedback_ids = team_checker_feedback_ids(ctx.contest, submissions, team_results)
    lock_service_available, review_lock_map = await _build_review_lock_context(request, ctx.contest, submissions)
    reaper_requeue_map = await _build_reaper_requeue_map(ctx.session, ctx.actor, submissions)

    return _html(
        templates.TemplateResponse(
            request,
            "contest/submissions_list.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "team_submissions_are_blind": _team_submissions_are_blind(ctx.actor, ctx.contest),
                "problem_map": problem_map,
                "submissions": submissions,
                "team_results": team_results,
                "checker_feedback_ids": checker_feedback_ids,
                "first_balloon_submission_ids": first_balloon_submission_ids,
                "lock_service_available": lock_service_available,
                "review_lock_map": review_lock_map,
                "reaper_requeue_map": reaper_requeue_map,
                "filter_problem_id": listing.filter_problem_id,
                "filter_autojudge": listing.filter_autojudge,
                "filter_final_verdict": listing.filter_final_verdict,
                "filter_judgment": listing.filter_judgment,
                "filter_team_id": listing.filter_team_id,
                "filter_team_options": listing.filter_team_options,
                "sort_by": normalized_sort,
            },
        )
    )


@router.get("/language-info", response_class=HTMLResponse, name="contest_submissions_language_info")
async def language_info_partial(
    request: Request,
    ctx: ContestContext = Depends(get_contest_context),
    language_id: str = Query(""),
) -> HTMLResponse:
    """Return compile/run command info for a contest language as an HTMX partial."""
    templates = request.app.state.templates
    ensure_allowed_role(ctx.actor, _ALLOWED)

    language = None
    if language_id:
        languages = await get_contest_languages(ctx.session, ctx.contest)
        lang_map = {lang.id: lang for lang in languages}
        language = lang_map.get(language_id)

    return _html(
        templates.TemplateResponse(
            request,
            "contest/submissions_language_info.html",
            {"contest": ctx.contest, "language": language},
        )
    )
