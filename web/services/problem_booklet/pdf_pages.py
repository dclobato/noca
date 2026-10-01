#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Append PDF pages to the booklet on A4.

Rendered parts are already A4. An uploaded statement may be Letter or any
other size, so each of its pages is scaled to fit A4 with its aspect ratio
kept, centred, and placed on a blank A4 page. Pages already A4 (portrait) are
appended untouched.

Page numbers are stamped here too (with :mod:`shared.services.pdf_footer`),
after assembly, because only the merged booklet knows each page's final
position: every part is rendered (or uploaded) on its own.
"""

from __future__ import annotations

from pathlib import Path

from pypdf import PageObject, PdfReader, PdfWriter, Transformation

from shared.services.pdf_footer import stamp_footer

A4_WIDTH = 595.276
A4_HEIGHT = 841.89

# Page sizes are floats rounded differently by every producer; a point of
# slack keeps an A4 page from being re-placed for no visible difference.
_TOLERANCE = 1.0


def _is_a4(page: PageObject) -> bool:
    box = page.mediabox
    return abs(float(box.width) - A4_WIDTH) <= _TOLERANCE and abs(float(box.height) - A4_HEIGHT) <= _TOLERANCE


def fit_to_a4(page: PageObject) -> PageObject:
    """Return ``page`` scaled and centred on a blank A4 page.

    Args:
        page: A page of any size; its rotation is folded into the content first.

    Returns:
        ``page`` itself when it already is portrait A4, else a new A4 page.
    """
    if page.rotation:
        page.transfer_rotation_to_content()
    if _is_a4(page):
        return page
    box = page.mediabox
    width, height = float(box.width), float(box.height)
    scale = min(A4_WIDTH / width, A4_HEIGHT / height)
    offset_x = (A4_WIDTH - width * scale) / 2
    offset_y = (A4_HEIGHT - height * scale) / 2
    transform = (
        Transformation().translate(-float(box.left), -float(box.bottom)).scale(scale).translate(offset_x, offset_y)
    )
    target = PageObject.create_blank_page(width=A4_WIDTH, height=A4_HEIGHT)
    target.merge_transformed_page(page, transform)
    return target


def append_a4(writer: PdfWriter, pdf: Path) -> None:
    """Append every page of ``pdf`` to ``writer``, each fitted to A4."""
    for page in PdfReader(pdf).pages:
        writer.add_page(fit_to_a4(page))


def stamp_page_numbers(writer: PdfWriter, *, first_page: int) -> None:
    """Number the booklet's pages from ``first_page`` on, starting at 1.

    The number sits in the bottom-right corner of every page from
    ``first_page`` (0-based) to the end, uploaded statement pages included, so
    the numbering runs continuously through the whole booklet.

    Args:
        writer: The assembled booklet.
        first_page: Index of the page that becomes page 1; earlier pages (the
            cover) stay unnumbered.
    """
    stamp_footer(writer.pages[first_page:], number_pages=True)
