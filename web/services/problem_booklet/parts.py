#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""One part of the problem booklet: a render job, or an author's PDF inserted as is."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from shared.services.render_spool import RenderJobSpec


@dataclass(frozen=True, slots=True)
class BookletPart:
    """One part of the booklet, in print order.

    Exactly one of ``spec`` (rendered by the renderer worker) and ``pdf_path``
    (an uploaded PDF statement, never rendered) is set.
    """

    label: str
    spec: RenderJobSpec | None = None
    pdf_path: Path | None = None

    def __post_init__(self) -> None:
        """Require exactly one source."""
        if (self.spec is None) == (self.pdf_path is None):
            raise ValueError("A booklet part needs exactly one of spec and pdf_path.")

    @property
    def render_hash(self) -> str | None:
        """The part's content address in the spool; ``None`` for an uploaded PDF."""
        return self.spec.render_hash if self.spec is not None else None
