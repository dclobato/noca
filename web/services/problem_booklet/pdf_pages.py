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

Page numbers are stamped here too, after assembly, because only the merged
booklet knows each page's final position: every part is rendered (or
uploaded) on its own.
"""

from __future__ import annotations

from pathlib import Path

from pypdf import PageObject, PdfReader, PdfWriter, Transformation
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

A4_WIDTH = 595.276
A4_HEIGHT = 841.89

# Page sizes are floats rounded differently by every producer; a point of
# slack keeps an A4 page from being re-placed for no visible difference.
_TOLERANCE = 1.0

_MM = 72 / 25.4

# Page-number placement: right-aligned on the text column's right edge (the
# 18mm side margin of print.css), with its baseline 10mm above the page edge,
# inside the 20mm bottom margin.
_NUMBER_RIGHT = 18 * _MM
_NUMBER_BASELINE = 10 * _MM
_NUMBER_SIZE = 9
_NUMBER_GREY = 0.35

# Helvetica is one of the PDF standard fonts, so nothing is embedded, and its
# digits all share one advance width (556/1000 em), which makes right
# alignment exact without font metrics.
_DIGIT_WIDTH = 0.556
_NUMBER_FONT = "/NocaPageNumber"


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


def _number_overlay(number: int, width: float, height: float) -> PageObject:
    label = str(number)
    x = width - _NUMBER_RIGHT - len(label) * _DIGIT_WIDTH * _NUMBER_SIZE
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    overlay = PageObject.create_blank_page(width=width, height=height)
    overlay[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject(_NUMBER_FONT): font})}
    )
    content = DecodedStreamObject()
    content.set_data(
        f"BT {_NUMBER_FONT} {_NUMBER_SIZE} Tf {_NUMBER_GREY} g "
        f"{x:.2f} {_NUMBER_BASELINE:.2f} Td ({label}) Tj ET".encode("ascii")
    )
    overlay[NameObject("/Contents")] = content
    return overlay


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
    for number, page in enumerate(writer.pages[first_page:], start=1):
        box = page.mediabox
        overlay = _number_overlay(number, float(box.width), float(box.height))
        page.merge_transformed_page(overlay, Transformation().translate(float(box.left), float(box.bottom)))
