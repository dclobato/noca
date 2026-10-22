#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""JSON feed of a badge, its share of active accounts, and a sample of its holders.

The badge holders modal on the owner, public and admin profile pages fetches
this when it opens (``arena/static/js/arena-badge-holders.js``). Visibility
filtering and the random draw happen here, on the server, so the browser never
receives a holder the viewer may not see. The global authentication gate runs
before the handler, and ``require_arena_user`` re-applies the per-request
account gates, so an unknown badge answers 404 only to a visitor who is
already allowed in.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.models.arena_users import ArenaUser
from arena.services.badge_holders_service import badge_holder_share, format_share, sample_badge_holders
from shared.enumerations import ARENA_BADGE_METADATA, ArenaBadge

router = APIRouter(tags=["arena-badges"], dependencies=[Depends(arena_user_read_rate_limit)])

# Each response is a fresh draw that may include holders only an administrator
# may see, so nothing -- browser or proxy -- may store or reuse it.
_NO_STORE = "private, no-store"


@router.get("/badges/{badge_key}/holders.json", name="arena_badge_holders")
async def arena_badge_holders(
    badge_key: str,
    request: Request,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return one badge, its share of active accounts, and up to 200 random holders.

    Args:
        badge_key: Badge identifier (an ``ArenaBadge`` value).
        request: Current HTTP request.
        current_user: The authenticated Arena user.
        session: Active database session.

    Returns:
        JSONResponse: ``{"badge": {"label", "description", "image_url"},
        "share_label": str | None, "holders": [{"name", "profile_url",
        "avatar_url"}]}``, never cached.

    Raises:
        HTTPException: 404 when ``badge_key`` is not a catalogued badge.
    """
    metadata = ARENA_BADGE_METADATA.get(badge_key)
    if metadata is None:
        raise HTTPException(status_code=404, detail="Badge not found")

    badge = ArenaBadge(badge_key)
    holders = await sample_badge_holders(session, badge, current_user.role)
    share = await badge_holder_share(session, badge)
    payload = {
        "badge": {
            "label": metadata["label"],
            "description": metadata["description"],
            "image_url": str(request.url_for("arena_static_img", path=f"badges/{metadata['image']}")),
        },
        "share_label": None if share is None else format_share(share),
        "holders": [
            {
                "name": holder.display_name,
                "profile_url": str(request.url_for("arena_user_profile_public", user_id=holder.user_id)),
                "avatar_url": (
                    f"{request.url_for('arena_user_avatar_by_id', user_id=holder.user_id)}?v={holder.avatar_revision}"
                ),
            }
            for holder in holders
        ],
    }
    return JSONResponse(payload, headers={"Cache-Control": _NO_STORE})
