#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Normalize problem figures for render jobs from either problem domain."""

from __future__ import annotations

import base64
from typing import Any

_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def render_problem_image(
    content_base64: str | None, mime: str | None, caption: str | None
) -> tuple[dict[str, Any] | None, dict[str, bytes]]:
    """Return figure metadata and bytes, omitting absent or invalid images.

    Args:
        content_base64: Stored base64 image bytes.
        mime: Stored image MIME type, defaulting to PNG.
        caption: Optional figure caption.

    Returns:
        The template image descriptor and the job's image files.
    """
    extension = _IMAGE_EXTENSIONS.get(mime or "image/png")
    if not content_base64 or extension is None:
        return None, {}
    try:
        content = base64.b64decode(content_base64, validate=True)
    except ValueError:
        return None, {}
    name = f"figure.{extension}"
    return {"name": name, "caption": caption}, {name: content}
