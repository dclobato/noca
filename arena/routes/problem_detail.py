#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Canonical and collection-context problem views sharing one detail implementation."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.models.arena_users import ArenaUser
from arena.routes.problem_list_back_state import problem_detail_url, problem_list_back_url
from arena.routes.problem_view_helpers import (
    _accessible_problem,
    _html,
    _relative_time,
    recheck_arena_problem_access,
)
from arena.services import (
    admin_collection_service,
    admin_problem_interaction_service,
    arena_problem_assignment_service,
    problem_browse_service,
)
from arena.services.arena_problem_set_language_service import submission_language_choices
from arena.services.arena_problem_set_service import (
    AcceptingSetInfo,
    problem_accepting_set_for_user,
)
from arena.services.problem_access_service import accepts_free_practice
from arena.services.problem_catalogue_query import safe_sort
from arena.services.problem_source_filter import normalize_source_filter
from arena.services.statement_language_service import safe_statement_language
from shared.db_schema.arena import arena_submissions
from shared.enumerations import (
    ArenaEditorialReleasePolicy,
    ProblemValidatorType,
)
from shared.http_params import DbId
from shared.services.arena_difficulty_display import difficulty_display
from shared.services.locked_testcase_reads import TestCaseNotPublic, TestCaseReadUnavailable
from shared.services.problem_definition_view import safe_validator_type
from shared.services.public_sample_text import SampleText, load_locked_public_samples

router = APIRouter(tags=["arena-problems"])


@router.get(
    "/problems/c/{slug}/{arena_number:dbid}", response_class=HTMLResponse, name="arena_collection_problem_detail"
)
@router.get("/problems/{arena_number:dbid}", response_class=HTMLResponse, name="arena_problem_detail")
async def arena_problem_detail(
    request: Request,
    arena_number: DbId,
    back_page: str = "1",
    back_search: str = "",
    back_sort_by: str = "",
    back_category_slugs: list[str] = Query(default=[]),
    back_language: str = "",
    back_collection_slug: str = "",
    back_judge_type: str = "",
    back_source: str = "",
    continue_submission: str | None = Query(default=None, alias="continue"),
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the problem detail page.

    Shows the problem statement, sample test cases, resource limits, and a
    submission stub panel.  Displays the current user's solve/attempt status
    if logged in.

    When the optional ``continue`` query parameter is provided, the route looks
    up that submission.  If it belongs to the current user and targets the same
    problem, its source code and language are pre-filled in the editor.

    Args:
        request: The current HTTP request.
        arena_number: Public arena number of the problem.
        back_page: Page number to restore when returning to the list.
        back_search: Search query to restore.
        back_sort_by: Sort key to restore.
        back_category_slugs: Category filter slugs to restore.
        back_language: Statement-language filter to restore.
        back_collection_slug: Collection scope to restore on the way back.
        back_judge_type: Judge-type filter to restore; it also keeps the prev/next
            arrows inside the judge type the list was filtered by.
        back_source: Exact-source filter to restore; like the judge type, it also
            keeps the prev/next arrows inside the filtered list.
        continue_submission: Optional submission UUID whose source code should
            pre-fill the editor.  Silently ignored if the submission does not
            belong to the current user or targets a different problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, author_info = result
    path_slug = request.path_params.get("slug")
    collection = None
    if path_slug is not None:
        collection = await admin_collection_service.get_collection_by_slug(session, path_slug)
        if collection is None or problem.collection_id != collection.id:
            target = request.url_for("arena_problem_detail", arena_number=arena_number).replace(query=request.url.query)
            if collection is not None:
                target = target.include_query_params(back_collection_slug=collection.slug)
            else:
                target = target.remove_query_params("back_collection_slug").remove_query_params("back_page")
            return RedirectResponse(str(target), status_code=302)
        back_collection_slug = collection.slug
    elif back_collection_slug:
        collection = await admin_collection_service.get_collection_by_slug(session, back_collection_slug)
        if collection is None:
            back_collection_slug = ""
            back_page = "1"
        else:
            back_collection_slug = collection.slug

    back_sort_by = safe_sort(back_sort_by, back_search)

    samples_unavailable = False
    validator_type = problem.validator_type
    sample_test_cases: list[SampleText] = []
    # PROBLEM_TESTCASE_DIR already resolves to the arena namespace (<root>/arena);
    # do not append ARENA_TC_SUBDIR again or the path becomes <root>/arena/arena.
    # Standard and output-checker samples show the same way, in full; read under
    # the problem lock and edit-journal fence so concurrent edits cannot expose
    # secret files.
    try:
        locked_samples = await load_locked_public_samples(
            session,
            domain="arena",
            problem_id=problem.id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=recheck_arena_problem_access(session, problem, current_user),
        )
    except TestCaseNotPublic as exc:
        raise HTTPException(status_code=404, detail="Problem not found") from exc
    except TestCaseReadUnavailable:
        samples_unavailable = True
    else:
        validator_type = locked_samples.validator_type
        sample_test_cases = locked_samples.samples

    # An interactive problem's public examples are conversations, not test cases.
    sample_interactions = await admin_problem_interaction_service.list_interactions(session, problem.id)

    solved_at: datetime | None = None
    tried_at: datetime | None = None
    relative_solved: str | None = None
    is_favorite: bool = False
    accepting_set: AcceptingSetInfo | None = None
    solved_at, tried_at, is_favorite = await problem_browse_service.get_user_problem_status(
        session, user_id=current_user.id, problem_id=problem.id
    )
    if solved_at is not None:
        relative_solved = _relative_time(solved_at)
    now = datetime.now(UTC)
    accepting_set = await problem_accepting_set_for_user(
        session,
        problem_id=problem.id,
        user_id=current_user.id,
        now=now,
    )
    # Flags each active language with the policy of the set this form ties to.
    language_choices = await submission_language_choices(
        session, problem_set_id=accepting_set.set_id if accepting_set else None
    )
    problem_set_assignments = await arena_problem_assignment_service.get_problem_assignment_overview(
        session,
        actor_id=current_user.id,
        actor_role=current_user.role,
        problem_id=problem.id,
        today=now.date(),
        now=now,
    )
    problem_set_assignment_options = (
        [
            {
                "class_id": group.class_id,
                "problem_sets": [
                    {"set_id": problem_set.set_id, "name": problem_set.name} for problem_set in group.problem_sets
                ],
            }
            for group in problem_set_assignments.eligible
        ]
        if problem_set_assignments is not None
        else []
    )

    # Resolve the optional ?continue=<submission_id> prefill
    prefill_source_code: str | None = None
    prefill_language_id: str | None = None
    if continue_submission:
        sub_row = (
            await session.execute(
                select(
                    arena_submissions.c.source_code,
                    arena_submissions.c.language_id,
                )
                .where(arena_submissions.c.id == continue_submission)
                .where(arena_submissions.c.user_id == current_user.id)
                .where(arena_submissions.c.problem_id == problem.id)
            )
        ).one_or_none()
        if sub_row is not None:
            prefill_source_code = sub_row[0]
            prefill_language_id = sub_row[1]

    # Parsed once and re-emitted in canonical form, so a garbage value is dropped
    # here instead of riding along on every arrow and back link.
    back_validator_type = safe_validator_type(back_judge_type)
    canonical_back_judge_type = back_validator_type.value if back_validator_type else ""
    back_source = normalize_source_filter(back_source)
    back_url = problem_list_back_url(
        request,
        back_page=back_page,
        back_search=back_search,
        back_sort_by=back_sort_by,
        back_category_slugs=back_category_slugs,
        back_language=back_language,
        back_collection_slug=back_collection_slug,
        back_judge_type=canonical_back_judge_type,
        back_source=back_source,
        collection_path=path_slug is not None,
    )
    back_url += f"#{problem.id}"
    difficulty = difficulty_display(
        problem.rating.rating if problem.rating else None,
        problem.rating.attempted_users if problem.rating else None,
        problem.expected_difficulty,
    )

    show_editorial_link = bool(problem.editorial) and (
        problem.editorial_release_policy is ArenaEditorialReleasePolicy.ALWAYS
        or (problem.editorial_release_policy is ArenaEditorialReleasePolicy.AFTER_AC and solved_at is not None)
    )
    editorial_url = (
        str(request.url_for("arena_problem_editorial_view", arena_number=arena_number)) if show_editorial_link else None
    )
    # Presentation-only hint: the editorial exists but is still gated behind an
    # Accepted verdict.  Mutually exclusive with ``editorial_url`` by construction.
    editorial_pending_ac = (
        bool(problem.editorial)
        and problem.editorial_release_policy is ArenaEditorialReleasePolicy.AFTER_AC
        and solved_at is None
    )

    # The arrows walk the list the reader came from, so they take the same
    # back-state the "Back to list" button does. An unknown collection slug here
    # simply means no scope: a bad back-param must not 404 a valid problem.
    back_collection = collection
    prev_number, next_number = await problem_browse_service.get_adjacent_problem_numbers(
        session,
        arena_number,
        category_slugs=back_category_slugs or None,
        collection_id=back_collection.id if back_collection else None,
        language=safe_statement_language(back_language),
        validator_type=back_validator_type,
        source=back_source,
        search=back_search,
        sort_by=back_sort_by,
    )
    prev_problem_url: str | None = None
    next_problem_url: str | None = None
    if prev_number is not None:
        prev_problem_url = problem_detail_url(
            request,
            arena_number=prev_number,
            back_page=back_page,
            back_search=back_search,
            back_sort_by=back_sort_by,
            back_category_slugs=back_category_slugs,
            back_language=back_language,
            back_collection_slug=back_collection_slug,
            back_judge_type=canonical_back_judge_type,
            back_source=back_source,
            collection_path=path_slug is not None,
        )
    if next_number is not None:
        next_problem_url = problem_detail_url(
            request,
            arena_number=next_number,
            back_page=back_page,
            back_search=back_search,
            back_sort_by=back_sort_by,
            back_category_slugs=back_category_slugs,
            back_language=back_language,
            back_collection_slug=back_collection_slug,
            back_judge_type=canonical_back_judge_type,
            back_source=back_source,
            collection_path=path_slug is not None,
        )

    # A retired or disabled problem keeps serving its existing assignments, so the
    # editor is offered only when create_arena_submission would actually accept it.
    free_practice_open = accepts_free_practice(enabled=problem.enabled, retired_at=problem.retired_at)
    can_submit = free_practice_open or accepting_set is not None

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "problems/problem_detail.html",
            {
                "current_user": current_user,
                "free_practice_open": free_practice_open,
                "can_submit": can_submit,
                "problem": problem,
                "author_info": author_info,
                "sample_test_cases": sample_test_cases,
                "samples_unavailable": samples_unavailable,
                "sample_interactions": sample_interactions,
                "language_choices": language_choices,
                "solved_at": solved_at,
                "tried_at": tried_at,
                "relative_solved": relative_solved,
                "is_favorite": is_favorite,
                "back_url": back_url,
                "back_page": back_page,
                "back_search": back_search,
                "back_sort_by": back_sort_by,
                "back_category_slugs": back_category_slugs,
                "back_collection_slug": back_collection_slug,
                "back_collection_path": path_slug is not None,
                "back_language": back_language,
                "back_judge_type": canonical_back_judge_type,
                "back_source": back_source,
                "difficulty": difficulty,
                "prefill_source_code": prefill_source_code,
                "prefill_language_id": prefill_language_id,
                "accepting_set": accepting_set,
                "problem_set_assignments": problem_set_assignments,
                "problem_set_assignment_options": problem_set_assignment_options,
                "has_custom_validator": validator_type is ProblemValidatorType.INTERACTIVE,
                "editorial_url": editorial_url,
                "editorial_pending_ac": editorial_pending_ac,
                "prev_problem_url": prev_problem_url,
                "next_problem_url": next_problem_url,
                "prev_problem_number": prev_number,
                "next_problem_number": next_number,
            },
        )
    )
