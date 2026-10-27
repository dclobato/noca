#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Atomic processed-logo updates, independent of collection metadata validation."""

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection
from shared.services.imageprocessing_service import ImageProcessingResult


async def update_logo(
    session: AsyncSession,
    collection: ArenaCollection,
    processed: ImageProcessingResult | None,
) -> None:
    """Replace or clear all logo fields and advance the cache revision.

    Args:
        session: Active database session; the caller owns the transaction.
        collection: Collection whose logo is being changed.
        processed: Validated image result, or None to remove the logo.
    """
    collection.logo_base64 = processed.imagem_base64 if processed else None
    collection.logo_thumbnail_base64 = processed.avatar_base64 if processed else None
    collection.logo_mime = processed.mime_type if processed else None
    previous = collection.updated_at
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=UTC)
    collection.updated_at = max(datetime.now(UTC), previous + timedelta(microseconds=1))
    await session.flush()
    # Presence reads the loaded MIME; the database enforces payload/MIME pairing.
