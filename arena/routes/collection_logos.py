#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Public collection images and administrator-only logo mutations."""

from base64 import b64decode
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.admin import require_arena_admin
from arena.dependencies.auth import require_arena_user
from arena.image_upload_limits import ARENA_LOGO_MAX_FILE_SIZE
from arena.models.arena_problems import ArenaCollection
from arena.models.arena_users import ArenaUser
from arena.services import admin_collection_service
from arena.services.collection_logo_service import update_logo
from shared.services.imageprocessing_service import ImageProcessingError, ImageProcessingService

router = APIRouter(tags=["arena-collections"])
admin_router = APIRouter(tags=["arena-admin"])
SessionDep = Annotated[AsyncSession, Depends(get_db)]
AdminDep = Annotated[ArenaUser, Depends(require_arena_admin)]


@router.get("/collections/{collection_id}/logo", name="arena_collection_logo")
async def collection_logo(collection_id: UUID, request: Request, session: SessionDep) -> Response:
    """Serve only the full payload explicitly selected for this public image."""
    row = (
        await session.execute(
            select(ArenaCollection.logo_base64, ArenaCollection.logo_mime).where(
                ArenaCollection.id == str(collection_id), ArenaCollection.logo_mime.is_not(None)
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Collection logo not found")
    service: ImageProcessingService = request.app.state.image_service
    return service.build_image_response(b64decode(row.logo_base64), row.logo_mime, request=request)


@admin_router.post("/collections/{collection_id}/logo", name="arena_admin_collection_logo")
async def collection_logo_update(
    collection_id: UUID,
    request: Request,
    session: SessionDep,
    admin: AdminDep,
    foto_cropada: Annotated[UploadFile | None, File()] = None,
    remove_logo: Annotated[str, Form()] = "",
) -> Response:
    """Save a separately cropped logo without submitting unsaved metadata."""
    collection = await admin_collection_service.get_collection(session, str(collection_id))
    if collection is None:
        raise HTTPException(status_code=404, detail="Collection not found")
    if remove_logo == "1":
        await update_logo(session, collection, None)
        await session.commit()
        return JSONResponse({"ok": True, "logo_url": ""})
    if foto_cropada is None or not foto_cropada.filename:
        return JSONResponse({"ok": False, "error": "Select an image or remove the current logo."}, status_code=400)
    service: ImageProcessingService = request.app.state.image_service
    try:
        processed = await service.process_upload_image(
            foto_cropada,
            avatar_size=64,
            max_file_size=ARENA_LOGO_MAX_FILE_SIZE,
            crop_aspect_ratio=True,
            aspect_width=1,
            aspect_height=1,
        )
        await update_logo(session, collection, processed)
    except (ImageProcessingError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
    await session.commit()
    url = request.url_for("arena_collection_logo", collection_id=collection.id).include_query_params(
        v=collection.updated_at.isoformat()
    )
    return JSONResponse({"ok": True, "logo_url": str(url)})


@router.get("/collections/{collection_id}/logo/{extra:path}", include_in_schema=False)
async def protected_logo_subpath(
    collection_id: str,
    extra: str,
    request: Request,
    current_user: Annotated[ArenaUser, Depends(require_arena_user)],
) -> Response:
    """Keep trailing/extra logo segments protected rather than auto-publicizing them."""
    if extra:
        raise HTTPException(status_code=404, detail="Not found")
    return RedirectResponse(str(request.url_for("arena_collection_logo", collection_id=collection_id)), status_code=307)
