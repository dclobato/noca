#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Build the print page for one job and resolve the assets it may load.

Chromium never touches the network: the page is served from a fictitious
origin (:data:`RENDER_ORIGIN`) through Playwright request interception, and
:func:`resolve_asset` is the complete list of what that origin serves -- the
shared vendor libraries, fonts, the shared Markdown pipeline scripts and
styles, and the renderer's own print assets. Anything else is aborted.

The page runs the *real* ``noca-markdown.js`` pipeline, so a printed statement
cannot disagree with what the browser shows.
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from jinja2 import Environment, FileSystemLoader, select_autoescape

import shared
from shared.services.render_spool import RenderJobSpec

RENDER_ORIGIN = "https://render.noca.invalid"
PAGE_PATH = "/index.html"

_RENDERER_DIR = Path(__file__).resolve().parent
_SHARED_DIR = Path(shared.__file__).resolve().parent
_SHARED_STATIC = _SHARED_DIR / "static"

#: URL prefix -> directory served under it. Nothing outside these trees loads.
_ASSET_ROOTS: dict[str, Path] = {
    "/static/vendor/": _SHARED_STATIC / "vendor",
    "/static/webfonts/": _SHARED_STATIC / "webfonts",
    "/static/js/": _SHARED_STATIC / "js",
    # Same prefix as Web and Arena: common.css @imports its siblings through it.
    "/static/shared-css/": _SHARED_STATIC / "css",
    "/renderer/": _RENDERER_DIR / "static",
}

_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}

_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")

#: Characters of a sample line that fit one side-by-side column: measured for
#: the 9pt IBM Plex Mono of `.noca-print-sample-table pre` on A4 with the print
#: margins. Keep it in step with `print.css`.
SIDE_BY_SIDE_MAX_COLUMNS = 44

# The renderer's own templates first, then the shared partials Web and Arena
# render the same pieces with (problem figure, interaction transcript), so the
# printed markup is the markup the shared stylesheet already styles.
_environment = Environment(
    loader=FileSystemLoader([_RENDERER_DIR / "templates", _SHARED_DIR / "template"]),
    autoescape=select_autoescape(default=True, default_for_string=True),
    keep_trailing_newline=True,
)


def build_page(spec: RenderJobSpec) -> str:
    """Return the print page HTML for one job.

    Args:
        spec: The job loaded from the spool.

    Returns:
        A complete HTML document; template fields and Markdown are escaped.
    """
    template = _environment.get_template(f"{spec.template.value}.html")
    return template.render(
        markdown=spec.markdown,
        fields=spec.fields,
        data=spec.data,
        color=_safe_color(spec.data.get("color")),
        image=_embedded_image(spec),
        samples_stacked=samples_need_stacking(spec.data.get("samples")),
        generated_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
    )


def samples_need_stacking(samples: object) -> bool:
    """Return whether a problem's samples print input above output.

    Side by side keeps short samples compact; a line wider than one column
    would wrap there, so every sample of that problem stacks instead and the
    input and output each get the full page width. Decided per problem, so a
    problem's samples share one layout.

    Args:
        samples: The job's ``samples`` data (a list of ``{input, output}``).

    Returns:
        ``True`` when any input or output line exceeds
        :data:`SIDE_BY_SIDE_MAX_COLUMNS`.
    """
    if not isinstance(samples, list):
        return False
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        for key in ("input", "output"):
            text = sample.get(key)
            if isinstance(text, str) and any(
                len(line.expandtabs(8)) > SIDE_BY_SIDE_MAX_COLUMNS for line in text.splitlines()
            ):
                return True
    return False


def _safe_color(value: object) -> str | None:
    """Return ``value`` when it is a ``#rrggbb`` colour, else ``None``."""
    return value if isinstance(value, str) and _COLOR_PATTERN.fullmatch(value) else None


def _embedded_image(spec: RenderJobSpec) -> dict[str, Any] | None:
    """Return the job's figure as a data URI payload, or ``None``.

    The MIME type comes from the file extension the spool already validated,
    never from job data, and the bytes travel inline so Chromium fetches nothing.
    """
    image = spec.data.get("image")
    if not isinstance(image, dict):
        return None
    name = image.get("name")
    if not isinstance(name, str) or name not in spec.images:
        return None
    caption = image.get("caption")
    return {
        "b64": base64.b64encode(spec.images[name]).decode("ascii"),
        "mime": _IMAGE_MIME[Path(name).suffix.lower()],
        "caption": caption if isinstance(caption, str) else None,
    }


def resolve_asset(url: str) -> tuple[Path, str] | None:
    """Map a request URL to an allowlisted file and its content type.

    Args:
        url: The URL Chromium requested.

    Returns:
        ``(path, content_type)`` for a servable asset, else ``None``.
    """
    parts = urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}" != RENDER_ORIGIN:
        return None
    path = unquote(parts.path)
    for prefix, root in _ASSET_ROOTS.items():
        if not path.startswith(prefix):
            continue
        candidate = (root / path.removeprefix(prefix)).resolve()
        content_type = _CONTENT_TYPES.get(candidate.suffix.lower())
        if content_type is None or not candidate.is_relative_to(root.resolve()) or not candidate.is_file():
            return None
        return candidate, content_type
    return None
