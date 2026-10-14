#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena help pages: ratings, languages, verdicts, and teacher similarity guidance."""

import logging
from dataclasses import dataclass
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user
from arena.models.arena_users import ArenaUser
from arena.routes.class_route_guards import is_manager, require_user
from arena.services.session_service import write_flash_message
from arena.services.similarity_help_examples import build_help_examples
from shared.db_schema import languages as languages_table
from shared.db_schema.arena import arena_rating_cycle_state
from shared.db_schema.arena.arena_rating_cycle_state import RATING_CYCLE_STATE_ID
from shared.enumerations import VERDICT_PRIORITY, ArenaExpectedDifficulty, Verdict
from shared.services.arena_difficulty_display import MIN_ATTEMPTS_FOR_DISPLAY
from shared.services.arena_rating import (
    ALPHA,
    BASE_POINTS,
    BETA,
    CONFIDENCE_SCALE,
    CONTRAST_GAIN_MAX,
    CONTRAST_GAIN_SCALE,
    GROWTH,
    MAX_RELEVANT_TRIES,
    PIVOT_BLEND_SCALE,
    PRIOR_SOLVE_RATE,
    PRIOR_SOLVE_RATE_MAX,
    PRIOR_SOLVE_RATE_MIN,
    PRIOR_TRIES,
    W_SOLVE_RATE,
    W_TRIES,
    _points_for_difficulty,
    prior_solve_rate_for_difficulty,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["arena-help"])


@router.get("/help/similarity", response_class=HTMLResponse, name="arena_help_similarity")
async def arena_help_similarity(
    request: Request,
    current_user: Annotated[ArenaUser | None, Depends(get_current_arena_user)],
) -> Response:
    """Explain similarity results to teachers and administrators only.

    The public Help prefix bypasses the global authentication gate, so this
    handler explicitly checks both authentication and role before rendering.

    Args:
        request: Current HTTP request.
        current_user: Authenticated user, or None for a guest.

    Returns:
        The private guide, a login redirect, or a dashboard permission warning.
    """
    viewer = require_user(request, current_user)
    if isinstance(viewer, RedirectResponse):
        return viewer
    if not is_manager(viewer):
        write_flash_message(request, "You do not have permission to view the similarity guide.", FlashCategory.WARNING)
        return RedirectResponse(str(request.url_for("arena_dashboard")), status_code=303)
    return _html(
        request.app.state.arena_templates.TemplateResponse(
            request,
            "help_similarity.html",
            {"current_user": viewer, "examples": build_help_examples()},
            headers={"Cache-Control": "private, no-store"},
        )
    )


_VERDICT_DESCRIPTIONS: dict[Verdict, str] = {
    Verdict.AC: (
        "Accepted — the submission produced the correct output for all test cases within the resource limits."
    ),
    Verdict.WA: "Wrong Answer — the output did not match the expected answer for at least one test case.",
    Verdict.CE: "Compilation Error — the source code could not be compiled or parsed by the language toolchain.",
    Verdict.RE: (
        "Runtime Error — the program terminated abnormally (non-zero exit code, crash, or signal)"
        " during at least one test case."
    ),
    Verdict.TLE: (
        "Time Limit Exceeded — the program did not finish within the allowed time for at least one test case."
    ),
    Verdict.MLE: (
        "Memory Limit Exceeded — the program exceeded the memory limit and was terminated by the OS (OOM kill)."
    ),
    Verdict.OLE: "Output Limit Exceeded — the program wrote more output than allowed and was terminated.",
    Verdict.PE: (
        "Presentation Error — the output is correct but formatted incorrectly (e.g. extra spaces, wrong line endings)."
    ),
}

# Position of each verdict in the judge's own aggregation precedence.
_VERDICT_SEVERITY: dict[Verdict, int] = {verdict: rank for rank, verdict in enumerate(VERDICT_PRIORITY)}


def _verdicts_by_severity() -> dict[Verdict, str]:
    """Return the verdict descriptions ordered most severe first.

    ``VERDICT_PRIORITY`` is the precedence the autojudge applies when aggregating
    across test cases: the first of those verdicts to appear anywhere is the one
    reported. Ordering the help key by it makes the page demonstrate the rule it
    states instead of listing the same verdicts in an unrelated order. A verdict
    missing from the priority list sorts last rather than raising, so adding one
    can never break this page.

    Returns:
        dict[Verdict, str]: Descriptions keyed by verdict, most severe first.
    """
    return {
        verdict: _VERDICT_DESCRIPTIONS[verdict]
        for verdict in sorted(
            _VERDICT_DESCRIPTIONS,
            key=lambda verdict: _VERDICT_SEVERITY.get(verdict, len(_VERDICT_SEVERITY)),
        )
    }


@dataclass(frozen=True)
class StdoutFlushHintPart:
    """One display segment in a stdout flush hint."""

    text: str
    is_code: bool


def _html(response: Any) -> HTMLResponse:
    """Cast a TemplateResponse to HTMLResponse for type-checker satisfaction."""
    return cast(HTMLResponse, response)


def _stdout_flush_hint_parts(hint: str | None) -> list[StdoutFlushHintPart]:
    """Split a backtick-marked stdout flush hint into display parts."""
    if not hint:
        return []
    parts: list[StdoutFlushHintPart] = []
    is_code = False
    for text in hint.split("`"):
        if text:
            parts.append(StdoutFlushHintPart(text=text, is_code=is_code))
        is_code = not is_code
    return parts


@router.get("/help", response_class=HTMLResponse, name="arena_help_index")
async def arena_help_index(
    request: Request,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
) -> HTMLResponse:
    """Render the Arena help landing page with links to each help topic.

    Args:
        request: The current HTTP request.
        current_user: Authenticated ``ArenaUser`` or ``None`` for guests.
    """
    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "help_index.html",
            {"current_user": current_user},
        )
    )


@router.get("/help/rating", response_class=HTMLResponse, name="arena_help_rating")
async def arena_help_rating(
    request: Request,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
) -> HTMLResponse:
    """Render the Arena rating system help page.

    Displays documentation on how problem difficulty, user score, and
    affiliation ratings are computed, along with the configured rating
    update interval.

    Args:
        request: The current HTTP request.
        current_user: Authenticated ``ArenaUser`` or ``None`` for guests.
    """
    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "help_rating.html",
            {
                "current_user": current_user,
                "rating_interval_text": getattr(request.app.state, "rating_interval_text", None),
                "affiliation_factor": getattr(request.app.state, "affiliation_rating_factor", None),
                "alpha": ALPHA,
                "beta": BETA,
                "prior_solve_rate": PRIOR_SOLVE_RATE,
                "prior_tries": PRIOR_TRIES,
                "max_relevant_tries": MAX_RELEVANT_TRIES,
                "w_solve_rate": W_SOLVE_RATE,
                "w_tries": W_TRIES,
                "base_points": BASE_POINTS,
                "growth": GROWTH,
                "pts_difficulty_1": round(_points_for_difficulty(1)),
                "pts_difficulty_10": round(_points_for_difficulty(100)),
                "pts_ratio": round(_points_for_difficulty(100) / _points_for_difficulty(1)),
                "confidence_scale": CONFIDENCE_SCALE,
                "contrast_gain_max": CONTRAST_GAIN_MAX,
                "contrast_gain_scale": CONTRAST_GAIN_SCALE,
                "pivot_blend_scale": PIVOT_BLEND_SCALE,
                "min_attempts_for_display": MIN_ATTEMPTS_FOR_DISPLAY,
                "prior_solve_rate_min": PRIOR_SOLVE_RATE_MIN,
                "prior_solve_rate_max": PRIOR_SOLVE_RATE_MAX,
                # Computed here from the same function the worker uses, so the
                # table can never drift from the code.
                "expected_difficulty_anchors": [
                    {
                        "label": level.label,
                        "display_value": level.display_value,
                        "prior_solve_rate": prior_solve_rate_for_difficulty(level.value),
                    }
                    for level in ArenaExpectedDifficulty
                ],
            },
        )
    )


@router.get(
    "/help/rating/difficulty-distribution",
    response_class=JSONResponse,
    name="arena_help_difficulty_distribution",
)
async def arena_help_difficulty_distribution(
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return the latest problem-difficulty histogram snapshot.

    Reads the singleton ``arena_rating_cycle_state`` row written by the rating
    worker at the end of every difficulty-recompute cycle. Returns an explicit
    empty shape when no snapshot has been computed yet.

    Args:
        session: Database session for reading the snapshot row.
    """
    row = (
        await session.execute(
            select(arena_rating_cycle_state.c.data, arena_rating_cycle_state.c.computed_at).where(
                arena_rating_cycle_state.c.id == RATING_CYCLE_STATE_ID
            )
        )
    ).first()
    if row is None or row.data is None:
        return JSONResponse(
            {
                "counts": [],
                "total_problems": 0,
                "unmeasured_problems": 0,
                "min_attempts": MIN_ATTEMPTS_FOR_DISPLAY,
                "computed_at": None,
            }
        )
    payload = dict(row.data)
    payload["computed_at"] = row.computed_at.isoformat() if row.computed_at else None
    return JSONResponse(payload)


@router.get("/help/languages", response_class=HTMLResponse, name="arena_help_languages")
async def arena_help_languages(
    request: Request,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the Arena languages and verdicts help page.

    Lists all active languages with their versions, compile/run commands, and
    stdout flush hints, and explains the meaning of each possible judgment verdict.

    Args:
        request: The current HTTP request.
        current_user: Authenticated ``ArenaUser`` or ``None`` for guests.
        session: Database session for language registry queries.
    """
    result = await session.execute(
        select(languages_table).where(languages_table.c.active == True).order_by(languages_table.c.name)  # noqa: E712
    )
    active_languages = [
        dict(row) | {"stdout_flush_hint_parts": _stdout_flush_hint_parts(row["stdout_flush_hint"])}
        for row in result.mappings()
    ]

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "help_languages.html",
            {
                "current_user": current_user,
                "languages": active_languages,
                "verdicts": _verdicts_by_severity(),
            },
        )
    )
