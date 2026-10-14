#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Connection URL builders with percent-encoded credentials.

A password (or user) containing ``@``, ``:``, ``/`` or ``#`` changes which part
of a naive f-string URL is parsed as the host, silently breaking the
connection. Every module's ``config.py`` and every container entrypoint must
build database and Valkey URLs through these helpers so they all agree on what
the credentials are.
"""

from __future__ import annotations

from urllib.parse import quote


def build_database_url(user: str, password: str, server: str, port: int, name: str) -> str:
    """Build the async-compatible PostgreSQL URL for SQLAlchemy.

    The user and password are percent-encoded with an empty ``safe`` set, so
    reserved characters cannot leak into the host part of the URL. The database
    name is inserted verbatim: SQLAlchemy does not decode ``%2F`` in the path,
    so encoding it would change which database is addressed.

    Args:
        user: Database user, before percent-encoding.
        password: Database password, before percent-encoding.
        server: PostgreSQL host.
        port: PostgreSQL port.
        name: Database name, used as-is.

    Returns:
        A ``postgresql+asyncpg://`` URL that round-trips through
        ``sqlalchemy.engine.make_url`` back to the original credentials.
    """
    return f"postgresql+asyncpg://{quote(user, safe='')}:{quote(password, safe='')}@{server}:{port}/{name}"


def build_valkey_url(
    server: str | None, port: int, db: int, user: str | None = None, password: str | None = None
) -> str:
    """Build the Redis-protocol URL for Valkey connections.

    The user and password are percent-encoded with an empty ``safe`` set. The
    authority section is only present when a password is set; a user without a
    password is meaningless to the Redis protocol and is dropped.

    Args:
        server: Valkey host. Typed as optional because the modules declare it
            so; the effective configuration always resolves a host.
        port: Valkey port.
        db: Valkey logical database index.
        user: Optional ACL username, before percent-encoding.
        password: Optional password, before percent-encoding.

    Returns:
        A ``redis://`` URL that round-trips through
        ``valkey.asyncio.ConnectionPool.from_url`` back to the original
        credentials.
    """
    auth = ""
    if user and password:
        auth = f"{quote(user, safe='')}:{quote(password, safe='')}@"
    elif password:
        auth = f":{quote(password, safe='')}@"
    return f"redis://{auth}{server}:{port}/{db}"
