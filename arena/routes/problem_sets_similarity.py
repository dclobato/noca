#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena teacher routes for the similarity report of a closed problem set.

Four read-only GET routes: the report page, the JSON of the aggregate and the
groups, the JSON of one problem's matrix, and the pair screen with the two
witness sources side by side. Every request authenticates again, checks that the
set belongs to the class in the URL (admins included), checks that the viewer
manages the class and that the deadline has elapsed, and projects the stored
results onto the roster read for that request.

The routes never run the engine, never write, never persist the reading
parameters and never touch a queue. They share the existing report rate-limit
budget. The page and the data routes do not grant access to anything through
their URL: sharing a link shares a reading, not a permission.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user
from arena.dependencies.export_rate_limit import arena_teacher_report_rate_limit
from arena.models.arena_users import ArenaUser
from arena.routes.class_route_guards import (
    ClassNavContext,
    html,
    problem_set_report_url,
    read_nav_context,
    require_problem_set_manager,
)
from arena.routes.submission_report_context import SIMILARITY_PAIR_BACK_CONTEXT
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
)
from arena.services.similarity_report.availability import load_report_scope
from arena.services.similarity_report.models import ReportScope, SimilarityReport
from arena.services.similarity_report.pair import EVIDENCE_GONE, SimilarityPairNotFoundError, load_pair_evidence
from arena.services.similarity_report.parameters import parse_reading_parameters, reading_query_params
from arena.services.similarity_report.people import load_avatar_revisions
from arena.services.similarity_report.reading import build_report, read_roster
from arena.services.similarity_report.serialization import serialize_report
from shared.enumerations import VERDICT_BADGE_CLASSES
from shared.services.similarity_reading import ReadingParameterError, RequestedParameters

router = APIRouter(tags=["arena-classes"])

_BASE = "/classes/{class_id}/problem-sets/{set_id}/similarity"
_PRIVATE = {"Cache-Control": "private, no-store"}


def _requested(request: Request) -> RequestedParameters:
    """Read the three reading parameters from the query string."""
    query = request.query_params
    try:
        return parse_reading_parameters(
            problems=query.getlist("problems"),
            threshold=query.get("threshold"),
            minimum_problems=query.get("n"),
        )
    except ReadingParameterError as exc:
        raise HTTPException(status_code=422, detail={"error": exc.code, "message": str(exc)}) from exc


async def _authorize(
    request: Request,
    current_user: ArenaUser | None,
    session: AsyncSession,
    *,
    class_id: str,
    set_id: str,
) -> RedirectResponse | tuple[ArenaUser, Any, ReportScope]:
    """Authorize the viewer and load what is stored for the set.

    Returns:
        A login redirect for guests, else the viewer, the class detail and the scope.

    Raises:
        HTTPException: 403 when the viewer does not manage the class, 404 when the
            class or set does not exist, they do not belong together, or the
            deadline has not elapsed.
    """
    viewer, class_detail = await require_problem_set_manager(request, current_user, class_id=class_id, session=session)
    if isinstance(viewer, RedirectResponse):
        return viewer
    try:
        scope = await load_report_scope(
            session,
            actor_id=viewer.id,
            actor_role=viewer.role,
            class_id=class_id,
            set_id=set_id,
            now=datetime.now(UTC),
        )
    except ArenaProblemSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Problem set not found") from exc
    except ArenaProblemSetPermissionError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    return viewer, class_detail, scope


async def _read_report(session: AsyncSession, scope: ReportScope, requested: RequestedParameters) -> SimilarityReport:
    """Read the report, turning an unacceptable parameter into a 422."""
    try:
        return await build_report(session, scope, requested)
    except ReadingParameterError as exc:
        raise HTTPException(status_code=422, detail={"error": exc.code, "message": str(exc)}) from exc


def _pair_url_builder(
    request: Request, scope: ReportScope, query: dict[str, str], nav: ClassNavContext
) -> Callable[[str, str, str], str]:
    """Return a function building the pair URL that keeps the reading and navigation."""
    suffix = urlencode({**query, **nav.params("problem-sets")})

    def build(problem_id: str, user_low: str, user_high: str) -> str:
        url = str(
            request.url_for(
                "arena_class_problem_set_similarity_pair",
                class_id=scope.class_id,
                set_id=scope.set_id,
                problem_id=problem_id,
                user_low=user_low,
                user_high=user_high,
            )
        )
        return f"{url}?{suffix}" if suffix else url

    return build


def _report_query(report: SimilarityReport) -> dict[str, str]:
    """Return the report's own reading parameters, empty when it has no reading."""
    return dict(reading_query_params(report.reading.parameters)) if report.reading else {}


@router.get(
    _BASE,
    response_class=HTMLResponse,
    name="arena_class_problem_set_similarity",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_similarity(
    request: Request,
    class_id: str,
    set_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the similarity report of a closed problem set.

    Args:
        request: Current HTTP request.
        class_id: UUID of the class; the set must belong to it.
        set_id: UUID of the problem set.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        The report page, or a login redirect for guests.

    Raises:
        HTTPException: 403/404 as :func:`_authorize`; 422 for an invalid
            ``problems``, ``threshold`` or ``n``.
    """
    requested = _requested(request)
    loaded = await _authorize(request, current_user, session, class_id=class_id, set_id=set_id)
    if isinstance(loaded, RedirectResponse):
        return loaded
    viewer, class_detail, scope = loaded
    report = await _read_report(session, scope, requested)
    nav = await read_nav_context(request)
    payload = serialize_report(report, _pair_url_builder(request, scope, _report_query(report), nav))
    in_groups = {member for group in report.reading.groups for member in group.members} if report.reading else set()
    avatar_revisions = await load_avatar_revisions(session, in_groups)
    templates = request.app.state.arena_templates
    response = html(
        templates.TemplateResponse(
            request,
            "classes/problem_set_similarity.html",
            {
                "current_user": viewer,
                "class_detail": class_detail,
                "class_id": class_id,
                "set_id": set_id,
                "report": report,
                "payload": payload,
                "names": report.names,
                "avatar_revisions": avatar_revisions,
                "nav_params": nav.params("problem-sets"),
                "back_url": problem_set_report_url(request, class_id=class_id, set_id=set_id, context=nav),
                "problem_meta": {item["problem_id"]: item for item in payload["problems"]},
                "data_url": str(
                    request.url_for("arena_class_problem_set_similarity_data", class_id=class_id, set_id=set_id)
                ),
            },
        )
    )
    response.headers.update(_PRIVATE)
    return response


@router.get(
    f"{_BASE}/data",
    name="arena_class_problem_set_similarity_data",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_similarity_data(
    request: Request,
    class_id: str,
    set_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Return the aggregate, groups and matrices for the requested parameters as JSON.

    Args:
        request: Current HTTP request.
        class_id: UUID of the class; the set must belong to it.
        set_id: UUID of the problem set.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        JSON with the scope, effective parameters, participants, aggregate,
        groups with their support edges, and every available problem's matrix.
        No source code and no submission identifier is included.

    Raises:
        HTTPException: 401-style login redirect is returned for guests; 403/404 as
            :func:`_authorize`; 422 for invalid parameters.
    """
    requested = _requested(request)
    loaded = await _authorize(request, current_user, session, class_id=class_id, set_id=set_id)
    if isinstance(loaded, RedirectResponse):
        return loaded
    _viewer, _detail, scope = loaded
    report = await _read_report(session, scope, requested)
    nav = await read_nav_context(request)
    payload = serialize_report(report, _pair_url_builder(request, scope, _report_query(report), nav))
    return JSONResponse(payload, headers=_PRIVATE)


@router.get(
    f"{_BASE}/problems/{{problem_id}}",
    name="arena_class_problem_set_similarity_problem",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_similarity_problem(
    request: Request,
    class_id: str,
    set_id: str,
    problem_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Return one problem's matrix and statistics as JSON.

    The matrix of a problem is independent of the problem selection used for the
    aggregate: a problem left out of the selection is still readable here.

    Args:
        request: Current HTTP request.
        class_id: UUID of the class; the set must belong to it.
        set_id: UUID of the problem set.
        problem_id: Live problem id from the frozen composition.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        JSON with the scope, the effective parameters and that problem's reading.

    Raises:
        HTTPException: 403/404 as :func:`_authorize`; 404 when the problem is not
            an available problem of the frozen composition or the report is not
            available; 422 for invalid parameters.
    """
    requested = _requested(request)
    loaded = await _authorize(request, current_user, session, class_id=class_id, set_id=set_id)
    if isinstance(loaded, RedirectResponse):
        return loaded
    _viewer, _detail, scope = loaded
    report = await _read_report(session, scope, requested)
    nav = await read_nav_context(request)
    payload = serialize_report(report, _pair_url_builder(request, scope, _report_query(report), nav))
    reading = payload.get("reading")
    if reading is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    match = next(
        (item for item in reading["problem_readings"] if item["problem_id"] == problem_id and item["available"]),
        None,
    )
    if match is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    body = {
        "set_id": payload["set_id"],
        "state": payload["state"],
        "analysis": payload["analysis"],
        "parameters": reading["parameters"],
        "participants": reading["participants"],
        "problem": next(item for item in payload["problems"] if item["problem_id"] == problem_id),
        "reading": match,
    }
    return JSONResponse(body, headers=_PRIVATE)


@router.get(
    f"{_BASE}/problems/{{problem_id}}/pairs/{{user_low}}/{{user_high}}",
    response_class=HTMLResponse,
    name="arena_class_problem_set_similarity_pair",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_similarity_pair(
    request: Request,
    class_id: str,
    set_id: str,
    problem_id: str,
    user_low: str,
    user_high: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the two witness sources of a stored pair side by side.

    Args:
        request: Current HTTP request.
        class_id: UUID of the class; the set must belong to it.
        set_id: UUID of the problem set.
        problem_id: Live problem id from the frozen composition.
        user_low: One participant of the pair, in canonical order.
        user_high: The other participant.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        The pair screen, or a login redirect for guests.

    Raises:
        HTTPException: 403/404 as :func:`_authorize`; 404 when the pair is not a
            stored pair of two active participants with valid witnesses, or the
            URL is not in canonical order.
    """
    loaded = await _authorize(request, current_user, session, class_id=class_id, set_id=set_id)
    if isinstance(loaded, RedirectResponse):
        return loaded
    viewer, class_detail, scope = loaded
    if not user_low < user_high:
        raise HTTPException(status_code=404, detail=EVIDENCE_GONE)
    roster = await read_roster(session, class_id)
    try:
        evidence = await load_pair_evidence(
            session, scope, roster=roster, problem_id=problem_id, user_a=user_low, user_b=user_high
        )
    except SimilarityPairNotFoundError as exc:
        raise HTTPException(status_code=404, detail=EVIDENCE_GONE) from exc

    query = {
        key: value for key in ("problems", "threshold", "n") if (value := request.query_params.get(key)) is not None
    }
    nav = await read_nav_context(request)
    report_url = str(request.url_for("arena_class_problem_set_similarity", class_id=class_id, set_id=set_id))
    back_query = {**query, **nav.params("problem-sets")}
    detail_links: dict[str, str] = {}
    for witness, peer in ((evidence.pair.left, evidence.pair.right), (evidence.pair.right, evidence.pair.left)):
        params = {
            "back_class_id": class_id,
            "back_set_id": set_id,
            "back_user_id": witness.user_id,
            "back_context": SIMILARITY_PAIR_BACK_CONTEXT,
            "sim_peer": peer.user_id,
            **{f"sim_{name}": value for name, value in query.items()},
            **nav.params("problem-sets"),
        }
        detail_links[witness.submission_id] = (
            f"{request.url_for('arena_submission_detail', submission_id=witness.submission_id)}?{urlencode(params)}"
        )
    templates = request.app.state.arena_templates
    response = html(
        templates.TemplateResponse(
            request,
            "classes/problem_set_similarity_pair.html",
            {
                "current_user": viewer,
                "class_detail": class_detail,
                "class_id": class_id,
                "set_id": set_id,
                "set_name": scope.set_name,
                "evidence": evidence,
                "pair": evidence.pair,
                "diff": evidence.diff,
                "detail_links": detail_links,
                "back_url": f"{report_url}?{urlencode(back_query)}" if back_query else report_url,
                "verdict_badge_classes": VERDICT_BADGE_CLASSES,
            },
        )
    )
    response.headers.update(_PRIVATE)
    return response
