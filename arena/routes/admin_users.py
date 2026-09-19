#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena admin user management — list and profile GET routes.

POST action routes live in admin_users_actions.py, admin_users_username.py, and
admin_users_consent.py.
Shared helpers (NavState, guards, redirect builder) live in admin_user_route_support.py.

GET routes provide paginated browsing and detailed inspection of Arena user
accounts from the admin panel.  Back-navigation query params forwarded from the
calling list view are preserved on the profile page as raw values (no role
normalization) so the breadcrumb link always returns the user to exactly the
list they came from.
"""

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi_flash import FlashDep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from arena.config import settings
from arena.database import get_db
from arena.dependencies.admin import require_arena_admin
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.models.arena_badges import ArenaUserBadge
from arena.models.arena_submissions import ArenaSubmission
from arena.models.arena_user_reputation import ArenaUserReputation
from arena.models.arena_users import ArenaUser
from arena.routes.admin_date_helpers import _effective_per_page, _local_midnight_to_utc, _parse_date_param
from arena.routes.admin_user_route_support import (
    _ALLOWED_PER_PAGE,
    _DEFAULT_PER_PAGE,
    _get_target_or_404,
    _html,
)
from arena.routes.presence import ARENA_PRESENCE_DOMAIN
from arena.services import (
    admin_login_history_service,
    admin_user_service,
    google_identity_service,
    google_signup_service,
    lockout_admin_service,
)
from arena.services.admin_user_transfer_service import deletion_preview
from arena.services.pagination_service import Pagination, build_pagination_params, clamp_page, parse_page
from arena.services.submission_list_service import (
    ARENA_SUBMISSIONS_PER_PAGE,
    SubmissionListRow,
    get_user_submissions,
)
from arena.services.user_stats_service import get_user_statistics
from arena.services.user_timezone_service import format_user_datetime, timezone_name_for_user
from shared.db_schema.arena.arena_heatmap import arena_user_submission_heatmap
from shared.db_schema.arena.arena_rating_history import arena_user_rating_history
from shared.enumerations import (
    ARENA_BADGE_METADATA,
    ARENA_NOTIFICATION_ICONS,
    ArenaRole,
    Verdict,
)
from shared.services.arena_notification_service import paginate_arena_notifications
from shared.services.auth_lockout_admin import ActiveLockout
from shared.services.auth_lockout_flow import format_remaining, lockout_store
from shared.services.user_presence import list_online_user_ids

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["arena-admin"], dependencies=[Depends(arena_user_read_rate_limit)])

_CREDITS_PER_PAGE = 25
_NOTIFICATIONS_PER_PAGE = 25
_SUBMISSIONS_PER_PAGE = ARENA_SUBMISSIONS_PER_PAGE
_LOGIN_HISTORY_ALLOWED_PER_PAGE: set[int] = {10, 25, 50, 100, 500}
_LOGIN_HISTORY_DEFAULT_PER_PAGE = 25


async def _online_user_ids(request: Request) -> set[str] | None:
    """Return the ids currently online, or ``None`` when presence cannot answer.

    ``None`` is the honest answer for both ways presence can be missing — the
    feature switched off, and Valkey unreachable — and is kept distinct from the
    empty set, which means nobody is online right now.
    """
    if not settings.PRESENCE_ENABLED:
        return None
    valkey = getattr(request.app.state, "valkey_runtime", None)
    if valkey is None:
        return None
    return await list_online_user_ids(
        valkey,
        domain=ARENA_PRESENCE_DOMAIN,
        ttl_seconds=settings.PRESENCE_TTL_SECONDS,
    )


@router.get("/users", response_class=HTMLResponse, name="arena_admin_user_list")
async def admin_user_list(
    request: Request,
    flash: FlashDep,
    page: str | None = None,
    per_page: str | None = None,
    search: str | None = None,
    role: str | None = None,
    can_edit: str | None = None,
    google: str | None = None,
    online: str | None = None,
    affiliation: str | None = None,
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the paginated Arena admin user list with search, role, affiliation, Google and presence filters.

    Presence is Valkey state rather than a column, so the live online population
    is read once per render and then used for both the Online column and the
    ``online`` filter — one source, so the column and the filter can never
    disagree about a row. When presence is switched off or Valkey cannot answer,
    the filter is *not* applied: silently listing every user as offline would be
    a confident wrong answer, so the page says the filter is unavailable instead.

    The ``affiliation`` filter accepts an affiliation id or the sentinel
    ``none`` (users with no affiliation link at all); any other value, like an
    unknown or stale id, filters nothing — the same lenient stance as the role
    filter, so a hand-edited URL never errors the page.
    """
    try:
        effective_per_page = int(per_page) if per_page else _DEFAULT_PER_PAGE
    except TypeError, ValueError:
        effective_per_page = _DEFAULT_PER_PAGE
    if effective_per_page not in _ALLOWED_PER_PAGE:
        effective_per_page = _DEFAULT_PER_PAGE

    try:
        role_filter: ArenaRole | None = ArenaRole(role) if role else None
    except ValueError:
        role_filter = None

    can_edit_only = can_edit == "1"
    # Tri-state on purpose: an operator looks either for the accounts that have a
    # Google door or for the ones that do not, and any other value means neither.
    google_linked = {"1": True, "0": False}.get(google or "")
    online_requested = {"1": True, "0": False}.get(online or "")

    online_user_ids = await _online_user_ids(request)
    presence_available = online_user_ids is not None
    online_filter = online_requested if presence_available else None

    # The dropdown data doubles as the validation set for the query value: an
    # id that names no current affiliation is not an error, it is no filter.
    affiliations = await admin_user_service.list_affiliation_options(session)
    affiliation_requested = (affiliation or "").strip()
    affiliation_id_filter: str | None = None
    unaffiliated_only = False
    affiliation_filter = ""
    if affiliation_requested == "none":
        unaffiliated_only = True
        affiliation_filter = "none"
    elif affiliation_requested and affiliation_requested in {a.id for a in affiliations}:
        affiliation_id_filter = affiliation_requested
        affiliation_filter = affiliation_requested

    pagination = await admin_user_service.list_users_paginated(
        session,
        page=parse_page(page),
        per_page=effective_per_page,
        search=search or "",
        role_filter=role_filter,
        can_edit_only=can_edit_only,
        google_linked=google_linked,
        online=online_filter,
        online_user_ids=online_user_ids,
        affiliation_id=affiliation_id_filter,
        unaffiliated_only=unaffiliated_only,
    )

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "admin/user_list.html",
            {
                "pagination": pagination,
                "search": search or "",
                "per_page": effective_per_page,
                "role_filter": role_filter,
                "can_edit_filter": can_edit_only,
                "google_filter": "" if google_linked is None else google or "",
                "online_filter": "" if online_requested is None else online or "",
                "affiliation_filter": affiliation_filter,
                "affiliations": affiliations,
                "online_user_ids": online_user_ids or set(),
                "presence_available": presence_available,
                "ArenaRole": ArenaRole,
                "current_user": admin,
            },
        )
    )


@router.get("/users/{user_id}", response_class=HTMLResponse, name="arena_admin_user_profile")
async def admin_user_profile(
    request: Request,
    user_id: str,
    flash: FlashDep,
    tab: str | None = None,
    credits_page: str | None = None,
    notifications_page: str | None = None,
    submissions_page: str | None = None,
    submissions_search: str | None = None,
    submissions_verdict: str | None = None,
    login_page: str | None = None,
    login_per_page: str | None = None,
    login_sort_dir: str = "desc",
    login_date_from: str | None = None,
    login_date_to: str | None = None,
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the admin view of an Arena user's profile, or raise 404 if not found.

    Shows personal/security details, AI credits, badges, notifications,
    submissions, and login history. Back-navigation query params are forwarded
    from the calling list view.
    """
    target = await _get_target_or_404(user_id, session)

    valid_tabs = {
        "personal-security",
        "credits",
        "badges",
        "notifications",
        "submissions",
        "login-history",
        "statistics",
        "reputation",
    }
    if credits_page is not None:
        active_tab = "credits"
    elif notifications_page is not None:
        active_tab = "notifications"
    elif any(value is not None for value in (submissions_page, submissions_search, submissions_verdict)):
        active_tab = "submissions"
    elif any(value is not None for value in (login_page, login_per_page, login_date_from, login_date_to)):
        active_tab = "login-history"
    else:
        active_tab = tab if tab in valid_tabs else "personal-security"

    credit_transactions = None
    if active_tab == "credits":
        credit_transactions = await admin_user_service.get_credit_transactions_paginated(
            session,
            user_id=target.id,
            params=build_pagination_params(credits_page, per_page=_CREDITS_PER_PAGE),
        )

    badges: list[ArenaUserBadge] = []
    if active_tab == "badges":
        badge_result = await session.scalars(
            select(ArenaUserBadge)
            .options(joinedload(ArenaUserBadge.submission).joinedload(ArenaSubmission.problem))
            .where(ArenaUserBadge.user_id == target.id)
            .order_by(ArenaUserBadge.awarded_at.desc(), ArenaUserBadge.id.desc())
        )
        badges = [badge for badge in badge_result.all() if badge.badge.value in ARENA_BADGE_METADATA]

    notifications: Pagination[object] | None = None
    if active_tab == "notifications":
        raw_notif_page = build_pagination_params(notifications_page, per_page=_NOTIFICATIONS_PER_PAGE)
        notif_rows, notif_total = await paginate_arena_notifications(
            session,
            user_id=target.id,
            page=raw_notif_page.page,
            per_page=_NOTIFICATIONS_PER_PAGE,
        )
        effective_notif_page = clamp_page(
            raw_notif_page.page,
            total=notif_total,
            per_page=_NOTIFICATIONS_PER_PAGE,
        )
        notifications = Pagination(
            items=notif_rows,
            page=effective_notif_page,
            per_page=_NOTIFICATIONS_PER_PAGE,
            total=notif_total,
        )

    submissions: Pagination[SubmissionListRow] | None = None
    if active_tab == "submissions":
        submissions = await get_user_submissions(
            session=session,
            user_id=target.id,
            search=submissions_search,
            verdict_filter=submissions_verdict,
            params=build_pagination_params(submissions_page, per_page=_SUBMISSIONS_PER_PAGE),
        )

    login_history = None
    resolved_login_per_page = _effective_per_page(
        login_per_page, allowed=_LOGIN_HISTORY_ALLOWED_PER_PAGE, default=_LOGIN_HISTORY_DEFAULT_PER_PAGE
    )
    resolved_login_sort_dir = "asc" if login_sort_dir == "asc" else "desc"
    if active_tab == "login-history":
        parsed_from = _parse_date_param(login_date_from)
        parsed_to = _parse_date_param(login_date_to)
        timezone_name = timezone_name_for_user(admin)
        date_from_utc = _local_midnight_to_utc(parsed_from, timezone_name) if parsed_from else None
        date_to_utc = _local_midnight_to_utc(parsed_to + timedelta(days=1), timezone_name) if parsed_to else None
        login_history = await admin_login_history_service.list_login_history_paginated(
            session,
            user_id=target.id,
            page=parse_page(login_page),
            per_page=resolved_login_per_page,
            sort_dir=resolved_login_sort_dir,
            date_from_utc=date_from_utc,
            date_to_utc=date_to_utc,
        )

    # The identity row is independent of the Google sign-in switch: an operator
    # who turned the feature off must still see, and be able to detach, the
    # identities it created.
    google_identity = None
    google_unlink_refusal = None
    lockouts: list[ActiveLockout] | None = []
    delete_preview = None
    if active_tab == "personal-security":
        google_identity = await google_identity_service.get_identity_for_user(session, target.id)
        if google_identity is not None:
            google_unlink_refusal = google_signup_service.admin_unlink_refusal(target)
        lockouts = await lockout_admin_service.describe_user_lockouts(lockout_store(request), target)
        if target.id != admin.id and target.role != ArenaRole.ARENA_ADMIN:
            delete_preview = await deletion_preview(session, target.id)

    reputation = None
    if active_tab == "reputation":
        reputation = await session.scalar(select(ArenaUserReputation).where(ArenaUserReputation.user_id == target.id))

    # Preserve raw back-navigation params without role normalization so the
    # breadcrumb link returns to exactly the list the admin came from.
    back_search = request.query_params.get("search", "")
    back_page = request.query_params.get("page", "1")
    back_per_page = request.query_params.get("per_page", str(_DEFAULT_PER_PAGE))
    back_role = request.query_params.get("role", "")
    back_can_edit = request.query_params.get("can_edit", "")
    back_google = request.query_params.get("google", "")
    back_online = request.query_params.get("online", "")
    back_affiliation = request.query_params.get("affiliation", "")

    back_params: dict[str, str] = {}
    if back_search:
        back_params["search"] = back_search
    if back_page and back_page != "1":
        back_params["page"] = back_page
    try:
        eff_per_page = int(back_per_page)
    except ValueError:
        eff_per_page = _DEFAULT_PER_PAGE
    if eff_per_page != _DEFAULT_PER_PAGE:
        back_params["per_page"] = str(eff_per_page)
    if back_role:
        back_params["role"] = back_role
    if back_can_edit == "1":
        back_params["can_edit"] = back_can_edit
    if back_google in {"0", "1"}:
        back_params["google"] = back_google
    if back_online in {"0", "1"}:
        back_params["online"] = back_online
    # Kept raw like back_role: the list route re-validates the value against
    # the live affiliation set, so a stale id in an old link filters nothing.
    if back_affiliation:
        back_params["affiliation"] = back_affiliation

    back_base = str(request.url_for("arena_admin_user_list"))
    back_url = f"{back_base}?{'&'.join(f'{k}={v}' for k, v in back_params.items())}" if back_params else back_base

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "admin/user_profile.html",
            {
                "target_user": target,
                "credit_transactions": credit_transactions,
                "badges": badges,
                "badge_metadata": ARENA_BADGE_METADATA,
                "notifications": notifications,
                "notification_icons": ARENA_NOTIFICATION_ICONS,
                "submissions": submissions,
                "submissions_search": submissions_search or "",
                "submissions_verdict": submissions_verdict or "",
                "all_verdicts": list(Verdict),
                "login_history": login_history,
                "login_per_page": resolved_login_per_page,
                "login_sort_dir": resolved_login_sort_dir,
                "login_date_from": login_date_from or "",
                "login_date_to": login_date_to or "",
                "reputation": reputation,
                "google_identity": google_identity,
                "google_unlink_refusal": google_unlink_refusal,
                "lockouts": lockouts or [],
                "lockouts_unavailable": lockouts is None,
                "deletion_preview": delete_preview,
                "format_remaining": format_remaining,
                "active_tab": active_tab,
                "back_url": back_url,
                "back_search": back_search,
                "back_page": back_page,
                "back_per_page": back_per_page,
                "back_role": back_role,
                "ArenaRole": ArenaRole,
                "current_user": admin,
            },
        )
    )


@router.get(
    "/users/{user_id}/rating-history",
    name="arena_admin_user_rating_history",
)
async def admin_user_rating_history(
    user_id: str,
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return a given Arena user's rating history for the last 24 months."""
    target = await _get_target_or_404(user_id, session)
    cutoff = datetime.now(tz=UTC) - timedelta(days=730)
    stmt = (
        select(arena_user_rating_history.c.computed_at, arena_user_rating_history.c.rating)
        .where(
            arena_user_rating_history.c.user_id == target.id,
            arena_user_rating_history.c.computed_at >= cutoff,
        )
        .order_by(arena_user_rating_history.c.computed_at.asc())
    )
    result = await session.execute(stmt)
    rows = result.fetchall()
    return JSONResponse(
        {
            "history": [
                {
                    "ts": row.computed_at.isoformat(),
                    "ts_display": format_user_datetime(row.computed_at, admin, "%Y-%m-%d"),
                    "rating": row.rating,
                }
                for row in rows
            ]
        }
    )


@router.get(
    "/users/{user_id}/statistics",
    name="arena_admin_user_statistics",
)
async def admin_user_statistics(
    user_id: str,
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return a given Arena user's precomputed verdict and language distributions."""
    target = await _get_target_or_404(user_id, session)
    payload = await get_user_statistics(session, target.id)
    if payload is None:
        return JSONResponse({"total_submissions": 0, "verdicts": [], "languages": [], "computed_at": None})
    return JSONResponse(payload)


@router.get(
    "/users/{user_id}/submission-heatmap",
    name="arena_admin_user_submission_heatmap",
)
async def admin_user_submission_heatmap(
    user_id: str,
    admin: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return the precomputed submission heatmap for a given Arena user."""
    target = await _get_target_or_404(user_id, session)
    row = (
        (
            await session.execute(
                select(
                    arena_user_submission_heatmap.c.data,
                    arena_user_submission_heatmap.c.range_start,
                    arena_user_submission_heatmap.c.range_end,
                    arena_user_submission_heatmap.c.computed_at,
                ).where(arena_user_submission_heatmap.c.user_id == target.id)
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        today = datetime.now(tz=UTC).date()
        start = (today - timedelta(days=363)).isoformat()
        end = today.isoformat()
        return JSONResponse({"heatmap": [], "range_start": start, "range_end": end, "computed_at": None})
    return JSONResponse(
        {
            "heatmap": row["data"],
            "range_start": row["range_start"],
            "range_end": row["range_end"],
            "computed_at": row["computed_at"].isoformat() if row["computed_at"] else None,
        }
    )
