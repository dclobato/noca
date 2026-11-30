#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Arena problem definition editor's create and update endpoints.

These handlers save metadata, the statement, editorial, illustration, and categories.
Test cases, the custom validator, and sample interactions belong to the separate
judgment-data pages and never ride this form's Save.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.admin import require_arena_problem_editor
from arena.models.arena_users import ArenaUser
from arena.routes.admin_problem_common import (
    get_problem_definition_or_403,
    problem_enablement_error,
)
from arena.routes.admin_problem_form_views import (
    edit_form_extras,
    form_fields,
    parse_expected_difficulty,
    problem_edit_url,
    problem_list_url,
    process_problem_image,
    render_problem_form,
    return_state,
    safe_next_path,
    selected_cats_data,
)
from arena.routes.admin_problem_judgment_urls import judgment_page_url
from arena.routes.admin_problem_new import resolve_choice_or_404
from arena.services import admin_collection_service, admin_problem_service
from arena.services.problem_output_limit_advisory import assess_problem_output_limits
from arena.services.problem_templates import unedited_template_field_errors
from arena.services.statement_language_service import (
    LanguageConflict,
    conflict_context,
    resolve_statement_language,
)
from shared.enumerations import ArenaEditorialReleasePolicy, ProblemValidatorType
from shared.http_params import PG_INT32_MAX
from shared.services.form_draft import confirm_form_draft, problem_definition_draft_key
from shared.services.imageprocessing_service import ImageProcessingError
from shared.services.output_limit_flash import flash_output_limit_advisories
from shared.services.problem_definition_view import TAB_EDITORIAL, TAB_METADATA, TAB_STATEMENT
from shared.services.problem_editor_save import (
    lock_problem_row,
)
from shared.services.problem_templates import UNEDITED_TEMPLATE_FLASH
from shared.services.public_export_generation import bump_public_export_generation

router = APIRouter(prefix="/admin", tags=["arena-admin-problems"])


def _parse_resource_limits(
    time_limit_ms: str,
    memory_limit_kb: str,
    pids_limit: str,
    output_limit_in_bytes: str,
) -> tuple[tuple[int, int, int, int] | None, dict[str, str]]:
    """Parse all Arena resource limits without falling into FastAPI's JSON 422."""
    raw_fields = (
        ("time_limit_ms", "Time limit (ms)", time_limit_ms),
        ("memory_limit_kb", "Memory limit (KB)", memory_limit_kb),
        ("pids_limit", "PIDs limit", pids_limit),
        ("output_limit_in_bytes", "Output limit (bytes)", output_limit_in_bytes),
    )
    values: list[int] = []
    errors: dict[str, str] = {}
    for field, label, raw in raw_fields:
        try:
            value = int(raw)
        except ValueError:
            errors[field] = f"{label} must be a whole number."
            continue
        if value < 1:
            errors[field] = f"{label} must be at least 1."
        elif value > PG_INT32_MAX:
            errors[field] = f"{label} must be at most {PG_INT32_MAX}."
        else:
            values.append(value)
    if errors:
        return None, errors
    return (values[0], values[1], values[2], values[3]), {}


def _problem_error_field(message: str) -> str:
    """Map a scalar service error back to the form field that owns it."""
    prefixes = {
        "Title": "title",
        "Author": "author",
        "Time limit": "time_limit_ms",
        "Memory limit": "memory_limit_kb",
        "PIDs limit": "pids_limit",
        "Output limit": "output_limit_in_bytes",
        "Markdown statement": "problem_statement",
        "Editorial": "editorial",
        "Expected difficulty": "expected_difficulty",
    }
    return next((field for prefix, field in prefixes.items() if message.startswith(prefix)), "")


def _problem_error_tab(field: str) -> str:
    """Return the definition tab that owns a problem service error field."""
    if field == "problem_statement":
        return TAB_STATEMENT
    if field == "editorial":
        return TAB_EDITORIAL
    return TAB_METADATA


@router.post("/problems/new/{validator_type}", name="arena_admin_problem_create")
async def admin_problem_create(
    request: Request,
    flash: FlashDep,
    validator_type: str,
    title: str = Form(""),
    author: str = Form(""),
    author_is_owner: bool = Form(False),
    source: str = Form(""),
    hide_author_show_source: bool = Form(False),
    time_limit_ms: str = Form("1000"),
    memory_limit_kb: str = Form("262144"),
    pids_limit: str = Form("64"),
    output_limit_in_bytes: str = Form("65536"),
    problem_statement: str = Form(""),
    editorial: str = Form(""),
    editorial_release_policy: str = Form(ArenaEditorialReleasePolicy.NEVER.value),
    category_ids: list[str] = Form(default=[]),
    collection_id: str = Form(""),
    return_page: str = Form("1"),
    return_per_page: str = Form("25"),
    return_search: str = Form(""),
    return_sort_by: str = Form(admin_problem_service.DEFAULT_SORT),
    return_owner_id: str = Form(""),
    return_category_slugs: list[str] = Form(default=[]),
    return_collection: str = Form(""),
    return_language: str = Form(""),
    return_status: str = Form(""),
    return_editorial: str = Form(""),
    return_judge_type: str = Form(""),
    # The list filter, not the problem's own `source` field above.
    return_source: str = Form(""),
    image: UploadFile = File(None),
    image_caption: str = Form(""),
    notes: str = Form(""),
    license: str = Form(""),
    statement_language: str = Form(""),
    expected_difficulty: str = Form(""),
    language_confirmed: str = Form(""),
    active_tab: str = Form(""),
    next_url: str = Form(""),
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Create a new Arena problem (always starts as disabled).

    The strategy comes from the validated route parameter and from nowhere else:
    any ``validator_type`` a crafted POST body carries is never read, so form
    tampering cannot select or change one.
    """
    strategy = resolve_choice_or_404(validator_type)
    safe_next = safe_next_path(next_url)
    back_url = safe_next or problem_list_url(
        request,
        page=return_page,
        per_page=return_per_page,
        search=return_search,
        sort_by=return_sort_by,
        owner_id=return_owner_id,
        category_slugs=return_category_slugs,
        collection=return_collection,
        language=return_language,
        status=return_status,
        editorial=return_editorial,
        judge_type=return_judge_type,
        source=return_source,
    )
    state = return_state(
        page=return_page,
        per_page=return_per_page,
        search=return_search,
        sort_by=return_sort_by,
        owner_id=return_owner_id,
        category_slugs=return_category_slugs,
        collection=return_collection,
        language=return_language,
        status=return_status,
        editorial=return_editorial,
        judge_type=return_judge_type,
        source=return_source,
    )
    form = form_fields(
        title=title,
        author=author,
        author_is_owner=author_is_owner,
        source=source,
        hide_author_show_source=hide_author_show_source,
        time_limit_ms=time_limit_ms,
        memory_limit_kb=memory_limit_kb,
        pids_limit=pids_limit,
        output_limit_in_bytes=output_limit_in_bytes,
        problem_statement=problem_statement,
        editorial=editorial,
        editorial_release_policy=editorial_release_policy,
        category_ids=category_ids,
        collection_id=collection_id,
        image_caption=image_caption,
        notes=notes,
        license=license,
        statement_language=statement_language,
        expected_difficulty=expected_difficulty,
    )

    async def render_error(
        language_conflict: dict[str, str] | None = None,
        *,
        errors: tuple[str, ...] = (),
        field_errors: dict[str, str] | None = None,
        error_tab: str | None = None,
    ) -> HTMLResponse:
        all_categories = await admin_problem_service.search_categories(session, query="", limit=200)
        all_collections = await admin_collection_service.list_collections(session)
        return render_problem_form(
            request,
            mode="create",
            validator_type=strategy,
            form=form,
            cats_data=selected_cats_data(all_categories, category_ids),
            all_collections=all_collections,
            back_url=back_url,
            state=state,
            current_user=current_user,
            language_conflict=language_conflict,
            next_url=safe_next,
            active_tab=error_tab or active_tab or None,
            errors=errors,
            field_errors=field_errors,
            status_code=422,
        )

    # An unedited starter is refused before anything else is checked or written:
    # saving it would publish placeholder text as the problem's statement or editorial.
    if template_errors := unedited_template_field_errors(problem_statement, editorial):
        flash(UNEDITED_TEMPLATE_FLASH, FlashCategory.WARNING)
        return await render_error(
            field_errors=template_errors,
            error_tab=TAB_STATEMENT if "problem_statement" in template_errors else TAB_EDITORIAL,
        )

    parsed_limits, limit_errors = _parse_resource_limits(
        time_limit_ms,
        memory_limit_kb,
        pids_limit,
        output_limit_in_bytes,
    )
    if limit_errors:
        return await render_error(
            errors=tuple(limit_errors.values()),
            field_errors=limit_errors,
            error_tab="metadata",
        )
    assert parsed_limits is not None
    time_limit_value, memory_limit_value, pids_limit_value, output_limit_value = parsed_limits

    # A stated language that disagrees with detection must be acknowledged before
    # anything is written, so a mistyped language never reaches the database.
    try:
        resolution = await resolve_statement_language(
            chosen_raw=statement_language,
            confirmed_raw=language_confirmed,
            statement=problem_statement,
            title=title,
        )
    except ValueError as exc:
        return await render_error(errors=(str(exc),), error_tab="metadata")
    if isinstance(resolution, LanguageConflict):
        return await render_error(
            language_conflict=conflict_context(resolution),
            error_tab="metadata",
        )
    resolved_language = resolution.language

    try:
        resolved_editorial_release_policy = ArenaEditorialReleasePolicy(editorial_release_policy)
    except ValueError:
        return await render_error(
            errors=("Choose a valid editorial release policy.",),
            field_errors={"editorial_release_policy": "Choose a valid editorial release policy."},
            error_tab=TAB_EDITORIAL,
        )

    try:
        resolved_expected_difficulty = parse_expected_difficulty(expected_difficulty)
    except ValueError as exc:
        return await render_error(
            errors=(str(exc),),
            field_errors={"expected_difficulty": str(exc)},
            error_tab=TAB_METADATA,
        )

    # Creation collects the problem *definition* only. Test cases, the custom
    # validator and sample interactions are authored on the judgment-data pages,
    # which this route redirects to on success -- so a form field naming any of
    # them is never read here.

    image_b64: str | None = None
    image_mime: str | None = None
    if image and image.filename:
        try:
            image_b64, image_mime = await process_problem_image(request, image)
        except (ImageProcessingError, ValueError) as exc:
            return await render_error(errors=(str(exc),), error_tab="statement")

    try:
        problem = await admin_problem_service.create_problem(
            session,
            caller_id=current_user.id,
            title=title,
            author=author or None,
            author_is_owner=author_is_owner,
            source=source or None,
            hide_author_show_source=hide_author_show_source,
            time_limit_ms=time_limit_value,
            memory_limit_kb=memory_limit_value,
            pids_limit=pids_limit_value,
            output_limit_in_bytes=output_limit_value,
            problem_statement=problem_statement,
            editorial=editorial,
            editorial_release_policy=resolved_editorial_release_policy,
            image_b64=image_b64,
            image_mime=image_mime,
            image_caption=image_caption or None,
            notes=notes or None,
            license=license or None,
            category_ids=category_ids,
            collection_id=collection_id,
            statement_language=resolved_language,
            expected_difficulty=resolved_expected_difficulty,
            validator_type=strategy,
        )
    except ValueError as exc:
        message = str(exc)
        field = _problem_error_field(message)
        return await render_error(
            errors=(message,),
            field_errors={field: message} if field else None,
            error_tab=_problem_error_tab(field),
        )

    # An Arena problem definition is entirely database columns -- the statement is
    # a text column, not a file -- and a new problem has no test cases yet. So this
    # create writes nothing to the filesystem and needs no staged swap: there is no
    # second system for a failed commit to leave inconsistent.
    output_limit_advisories = await assess_problem_output_limits(session, problem)
    await session.commit()
    flash_output_limit_advisories(flash, output_limit_advisories)
    confirm_form_draft(request, problem_definition_draft_key("arena", validator_type=strategy.value))
    flash(f"Problem #{problem.arena_number} created (disabled).", FlashCategory.SUCCESS)
    if safe_next:
        return RedirectResponse(url=safe_next, status_code=303)
    # A problem judged by a validator program -- interactive or output checker --
    # cannot be judged at all until that program compiles, so creation lands on its
    # page; a standard problem starts at its test cases. The form posts to a bare
    # URL, so the list-return state rides in the body and must be rebuilt into the
    # query the judgment pages carry forward.
    # ``back_url`` is the list URL here (a ``next`` returned above) and keeps only
    # non-default state, so a plain create still lands on a clean URL.
    list_query = urlsplit(back_url).query
    judgment_page = "test-cases" if strategy is ProblemValidatorType.STANDARD else "validator"
    return RedirectResponse(
        url=judgment_page_url(request, problem.id, judgment_page, query=list_query),
        status_code=303,
    )


@router.post("/problems/{problem_id}/edit", name="arena_admin_problem_update")
async def admin_problem_update(
    request: Request,
    problem_id: str,
    flash: FlashDep,
    title: str = Form(""),
    author: str = Form(""),
    author_is_owner: bool = Form(False),
    source: str = Form(""),
    hide_author_show_source: bool = Form(False),
    time_limit_ms: str = Form("1000"),
    memory_limit_kb: str = Form("262144"),
    pids_limit: str = Form("64"),
    output_limit_in_bytes: str = Form("65536"),
    problem_statement: str = Form(""),
    editorial: str = Form(""),
    editorial_release_policy: str = Form(ArenaEditorialReleasePolicy.NEVER.value),
    category_ids: list[str] = Form(default=[]),
    collection_id: str = Form(""),
    return_page: str = Form("1"),
    return_per_page: str = Form("25"),
    return_search: str = Form(""),
    return_sort_by: str = Form(admin_problem_service.DEFAULT_SORT),
    return_owner_id: str = Form(""),
    return_category_slugs: list[str] = Form(default=[]),
    return_collection: str = Form(""),
    return_language: str = Form(""),
    return_status: str = Form(""),
    return_editorial: str = Form(""),
    return_judge_type: str = Form(""),
    # The list filter, not the problem's own `source` field above.
    return_source: str = Form(""),
    next_url: str = Form(""),
    clear_image: bool = Form(False),
    image: UploadFile = File(None),
    image_caption: str = Form(""),
    notes: str = Form(""),
    license: str = Form(""),
    statement_language: str = Form(""),
    expected_difficulty: str = Form(""),
    language_confirmed: str = Form(""),
    active_tab: str = Form(""),
    save_action: str = Form(""),
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Save what the problem *is*: metadata, statement, editorial, illustration, categories.

    What judging runs against -- test cases, the validator, sample interactions --
    is edited on its own pages and applies as it is clicked. This save briefly
    carried all of it, which meant one form held a problem's entire test data.
    """
    problem = await get_problem_definition_or_403(problem_id, current_user, session)
    # Serialize against another save of the same problem *before* its test cases
    # are read: two saves that both snapshot the live directory would each stage a
    # complete replacement, and the loser would quietly reinstate what the winner
    # replaced.
    if not await lock_problem_row(session, "arena", problem.id):
        raise HTTPException(status_code=404, detail="Problem not found")
    safe_next = safe_next_path(next_url)
    back_url = safe_next or problem_list_url(
        request,
        page=return_page,
        per_page=return_per_page,
        search=return_search,
        sort_by=return_sort_by,
        owner_id=return_owner_id,
        category_slugs=return_category_slugs,
        collection=return_collection,
        language=return_language,
        status=return_status,
        editorial=return_editorial,
        judge_type=return_judge_type,
        source=return_source,
        anchor=problem.id,
    )
    state = return_state(
        page=return_page,
        per_page=return_per_page,
        search=return_search,
        sort_by=return_sort_by,
        owner_id=return_owner_id,
        category_slugs=return_category_slugs,
        collection=return_collection,
        language=return_language,
        status=return_status,
        editorial=return_editorial,
        judge_type=return_judge_type,
        source=return_source,
    )
    form = form_fields(
        title=title,
        author=author,
        author_is_owner=author_is_owner,
        source=source,
        hide_author_show_source=hide_author_show_source,
        time_limit_ms=time_limit_ms,
        memory_limit_kb=memory_limit_kb,
        pids_limit=pids_limit,
        output_limit_in_bytes=output_limit_in_bytes,
        problem_statement=problem_statement,
        editorial=editorial,
        editorial_release_policy=editorial_release_policy,
        category_ids=category_ids,
        collection_id=collection_id,
        image_caption=image_caption,
        notes=notes,
        license=license,
        statement_language=statement_language,
        expected_difficulty=expected_difficulty,
    )

    async def render_error(
        language_conflict: dict[str, str] | None = None,
        *,
        errors: tuple[str, ...] = (),
        field_errors: dict[str, str] | None = None,
        error_tab: str | None = None,
    ) -> HTMLResponse:
        all_categories, all_collections, problem_owner, deletion_blockers = await edit_form_extras(
            problem,
            current_user,
            session,
        )
        return render_problem_form(
            request,
            mode="edit",
            problem=problem,
            form=form,
            cats_data=selected_cats_data(all_categories, category_ids),
            all_collections=all_collections,
            back_url=back_url,
            next_url=safe_next,
            state=state,
            problem_owner=problem_owner,
            deletion_blockers=deletion_blockers,
            current_user=current_user,
            language_conflict=language_conflict,
            save_action=save_action,
            active_tab=error_tab or active_tab or None,
            errors=errors,
            field_errors=field_errors,
            reselect_uploads=("the problem illustration",) if image and image.filename else (),
            status_code=422,
        )

    if save_action not in {"enable", "disable", "keep_editing"}:
        return await render_error(
            errors=("Choose Save and keep editing, Save and enable, or Save and disable.",),
            error_tab=active_tab or "metadata",
        )

    # An unedited starter is refused before anything else is checked or written:
    # saving it would publish placeholder text as the problem's statement or editorial.
    if template_errors := unedited_template_field_errors(problem_statement, editorial):
        flash(UNEDITED_TEMPLATE_FLASH, FlashCategory.WARNING)
        return await render_error(
            field_errors=template_errors,
            error_tab=TAB_STATEMENT if "problem_statement" in template_errors else TAB_EDITORIAL,
        )

    parsed_limits, limit_errors = _parse_resource_limits(
        time_limit_ms,
        memory_limit_kb,
        pids_limit,
        output_limit_in_bytes,
    )
    if limit_errors:
        return await render_error(
            errors=tuple(limit_errors.values()),
            field_errors=limit_errors,
            error_tab="metadata",
        )
    assert parsed_limits is not None
    time_limit_value, memory_limit_value, pids_limit_value, output_limit_value = parsed_limits

    # A stated language that disagrees with detection must be acknowledged before
    # anything is written, so a mistyped language never reaches the database.
    try:
        resolution = await resolve_statement_language(
            chosen_raw=statement_language,
            confirmed_raw=language_confirmed,
            statement=problem_statement,
            title=title,
        )
    except ValueError as exc:
        return await render_error(errors=(str(exc),), error_tab="metadata")
    if isinstance(resolution, LanguageConflict):
        return await render_error(
            language_conflict=conflict_context(resolution),
            error_tab="metadata",
        )
    resolved_language = resolution.language

    try:
        resolved_editorial_release_policy = ArenaEditorialReleasePolicy(editorial_release_policy)
    except ValueError:
        return await render_error(
            errors=("Choose a valid editorial release policy.",),
            field_errors={"editorial_release_policy": "Choose a valid editorial release policy."},
            error_tab=TAB_EDITORIAL,
        )

    try:
        resolved_expected_difficulty = parse_expected_difficulty(
            expected_difficulty, current=problem.expected_difficulty
        )
    except ValueError as exc:
        return await render_error(
            errors=(str(exc),),
            field_errors={"expected_difficulty": str(exc)},
            error_tab=TAB_METADATA,
        )

    image_b64: str | None = None
    image_mime: str | None = None
    if image and image.filename:
        try:
            image_b64, image_mime = await process_problem_image(request, image)
        except (ImageProcessingError, ValueError) as exc:
            return await render_error(errors=(str(exc),), error_tab="statement")

    try:
        await admin_problem_service.update_problem(
            session,
            problem,
            title=title,
            author=author or None,
            author_is_owner=author_is_owner,
            source=source or None,
            hide_author_show_source=hide_author_show_source,
            time_limit_ms=time_limit_value,
            memory_limit_kb=memory_limit_value,
            pids_limit=pids_limit_value,
            output_limit_in_bytes=output_limit_value,
            problem_statement=problem_statement,
            editorial=editorial,
            editorial_release_policy=resolved_editorial_release_policy,
            image_b64=image_b64,
            image_mime=image_mime,
            image_caption=image_caption or None,
            notes=notes or None,
            license=license or None,
            clear_image=clear_image,
            category_ids=category_ids,
            collection_id=collection_id,
            statement_language=resolved_language,
            expected_difficulty=resolved_expected_difficulty,
        )
    except ValueError as exc:
        message = str(exc)
        field = _problem_error_field(message)
        return await render_error(
            errors=(message,),
            field_errors={field: message} if field else None,
            error_tab=_problem_error_tab(field),
        )

    # ``save_action`` names the *target* state rather than toggling, so the gate
    # applies whenever that target is "enabled" -- not only on the disabled to
    # enabled transition. A problem can lose its last test case while enabled
    # (removing it is allowed and leaves an incomplete draft), and gating the
    # transition alone would let that Save keep an unjudgeable problem published.
    # "Save and disable" stays ungated, so a broken problem can still be edited.
    # "Save and keep editing" preserves the current enabled state.
    if save_action == "enable":
        enable = True
    elif save_action == "disable":
        enable = False
    else:
        enable = problem.enabled

    if enable:
        gate_error = await problem_enablement_error(session, problem)
        if gate_error is not None:
            message = (
                f"Cannot enable this problem. {gate_error}"
                if save_action == "enable"
                else f"Cannot keep this problem enabled. {gate_error}"
            )
            return await render_error(
                errors=(message,),
                error_tab=active_tab or "metadata",
            )
    problem.enabled = enable

    # Arena statements are Markdown in the database, so this save writes no file
    # at all: there is nothing to stage, and it commits directly.
    # The definition editor commits without a swap, so the public export counter
    # must be bumped here or a title/statement edit would leave a stale package cached.
    await bump_public_export_generation(session, "arena", problem.id)
    output_limit_advisories = await assess_problem_output_limits(session, problem)
    await session.commit()
    flash_output_limit_advisories(flash, output_limit_advisories)
    confirm_form_draft(request, problem_definition_draft_key("arena", problem_id=problem.id))
    if save_action == "keep_editing":
        edit_url = problem_edit_url(
            request,
            problem.id,
            tab=active_tab,
            page=return_page,
            per_page=return_per_page,
            search=return_search,
            sort_by=return_sort_by,
            owner_id=return_owner_id,
            category_slugs=return_category_slugs,
            collection=return_collection,
            language=return_language,
            status=return_status,
            editorial=return_editorial,
            judge_type=return_judge_type,
            source=return_source,
            next_url=safe_next,
        )
        flash(f"Problem #{problem.arena_number} saved.", FlashCategory.SUCCESS)
        return RedirectResponse(url=edit_url, status_code=303)

    publication_state = "enabled" if problem.enabled else "disabled"
    flash(
        f"Problem #{problem.arena_number} updated and {publication_state}.",
        FlashCategory.SUCCESS,
    )
    return RedirectResponse(url=safe_next or back_url, status_code=303)
