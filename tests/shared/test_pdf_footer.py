#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The PDF page footer stamp.

Contract: the credit prints on every page and the number only when asked, both
as extractable text; characters outside Helvetica's encoding and PDF string
delimiters never break the page.
"""

from __future__ import annotations

import io

from pypdf import PdfReader, PdfWriter

from shared.services.pdf_footer import stamp_footer


def _stamped(pages: int, **kwargs: object) -> list[str]:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595.276, height=841.89)
    stamp_footer(writer.pages, **kwargs)  # type: ignore[arg-type]
    out = io.BytesIO()
    writer.write(out)
    return [page.extract_text() for page in PdfReader(out).pages]


def test_credit_and_numbers_print_on_every_page() -> None:
    texts = _stamped(2, credit="Powered by NOCA v1.0", number_pages=True)

    assert "Powered by NOCA v1.0" in texts[0] and "1" in texts[0]
    assert "Powered by NOCA v1.0" in texts[1] and "2" in texts[1]


def test_credit_alone_prints_no_number() -> None:
    assert _stamped(1, credit="Powered by NOCA") == ["Powered by NOCA"]


def test_accents_and_delimiters_print_literally() -> None:
    (text,) = _stamped(1, credit="Maratona (São Paulo) \\ ✓")

    assert text == "Maratona (São Paulo) \\ ?"
