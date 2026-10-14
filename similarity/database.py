#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Database engine factory for the similarity worker.

The worker reads and writes only through SQLAlchemy Core on the shared schema,
with short connections: the source opens one per operation and nothing is held
while Dolos runs. The pool is therefore small.

Statement echo is deliberately off at every log level. Publication statements
carry participant and submission ids as bound parameters, and a worker log must
never contain them, so parameters are hidden even from error messages.
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def create_engine(db_url: str) -> AsyncEngine:
    """Create the async engine of the similarity worker.

    Args:
        db_url: PostgreSQL async URL (``postgresql+asyncpg://...``).

    Returns:
        An engine with a small pool, no statement echo and hidden parameters.
    """
    # The engine loggers must not emit below WARNING even if a root handler is
    # at DEBUG: set them here, where the engine is created.
    for name in ("sqlalchemy.engine", "sqlalchemy.pool"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return create_async_engine(
        db_url,
        echo=False,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=3,
        max_overflow=2,
        pool_recycle=3600,
    )
