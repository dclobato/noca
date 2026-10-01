#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Stamp a page footer -- a credit line and page numbers -- onto finished PDF pages.

The footer is drawn after printing, not by Chromium, because only the finished
document knows how many pages it has: the renderer numbers a problem only when
it spans more than one page, and the Web booklet numbers its pages only after
merging every part.

Both items sit inside the 20mm bottom margin of ``renderer/static/print.css``,
with their baseline 10mm above the page edge: the credit on the text column's
left edge, the number on its right edge (the 18mm side margins).
"""

from __future__ import annotations

from collections.abc import Iterable

from pypdf import PageObject, Transformation
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

_MM = 72 / 25.4

_SIDE_MARGIN = 18 * _MM
_BASELINE = 10 * _MM
_SIZE = 9
_GREY = 0.35

# Helvetica is one of the PDF standard fonts, so nothing is embedded, and its
# digits all share one advance width (556/1000 em), which makes right
# alignment exact without font metrics.
_DIGIT_WIDTH = 0.556
_FONT = "/NocaFooter"


def _pdf_string(text: str) -> str:
    """Return ``text`` as a PDF literal string in Helvetica's WinAnsi encoding.

    Characters outside WinAnsi (cp1252) print as ``?``.
    """
    encoded = text.encode("cp1252", errors="replace").decode("latin-1")
    escaped = encoded.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"({escaped})"


def _overlay(width: float, *, credit: str | None, number: int | None) -> PageObject:
    """Return a transparent page of ``width`` carrying the footer's text."""
    commands = []
    if credit:
        commands.append(
            f"BT {_FONT} {_SIZE} Tf {_GREY} g {_SIDE_MARGIN:.2f} {_BASELINE:.2f} Td {_pdf_string(credit)} Tj ET"
        )
    if number is not None:
        label = str(number)
        x = width - _SIDE_MARGIN - len(label) * _DIGIT_WIDTH * _SIZE
        commands.append(f"BT {_FONT} {_SIZE} Tf {_GREY} g {x:.2f} {_BASELINE:.2f} Td ({label}) Tj ET")
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        }
    )
    overlay = PageObject.create_blank_page(width=width, height=_BASELINE * 3)
    overlay[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject(_FONT): font})}
    )
    content = DecodedStreamObject()
    content.set_data("\n".join(commands).encode("latin-1"))
    overlay[NameObject("/Contents")] = content
    return overlay


def stamp_footer(pages: Iterable[PageObject], *, credit: str | None = None, number_pages: bool = False) -> None:
    """Stamp a footer onto each of ``pages``, in place.

    Args:
        pages: The pages to stamp, in reading order.
        credit: Text for the bottom-left corner of every page, if any.
        number_pages: Whether to number the pages from 1 in the bottom-right corner.
    """
    for number, page in enumerate(pages, start=1):
        box = page.mediabox
        overlay = _overlay(float(box.width), credit=credit, number=number if number_pages else None)
        page.merge_transformed_page(overlay, Transformation().translate(float(box.left), float(box.bottom)))
