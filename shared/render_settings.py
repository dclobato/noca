#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Settings every render *producer* reads (see ``shared.services.render_spool``).

A mixin rather than fields on each module's ``Settings``: a producer (Web or Arena) needs the
same two values with the same validation, and the renderer worker defines its
own (required) ``NOCA_SPOOL_DIR`` in ``renderer.config``.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class RenderProducerSettings(BaseSettings):
    """Spool location and job deadline for processes that enqueue renders."""

    SPOOL_DIR: Path | None = Field(
        default=None,
        description=(
            "Absolute directory shared with the renderer worker: render jobs are written below "
            "jobs/ and rendered PDFs are read from cache/. When unset, PDF rendering is disabled."
        ),
    )
    RENDER_JOB_TTL_SECONDS: int = Field(
        default=300,
        ge=30,
        le=3600,
        description=(
            "Deadline of one render job: the renderer skips a job nobody has been waiting for "
            "this long, and a job lost to a renderer crash is re-enqueued after it."
        ),
    )

    @field_validator("SPOOL_DIR", mode="before")
    @classmethod
    def normalize_spool_dir(cls, v: object) -> object:
        """Treat a blank value as unset and require an absolute path otherwise."""
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        if not Path(str(v)).is_absolute():
            raise ValueError("NOCA_SPOOL_DIR must be an absolute path.")
        return v
