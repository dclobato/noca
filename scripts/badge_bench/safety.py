#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Guards that keep the benchmark away from every database it does not own.

The benchmark creates, clones, migrates, writes and drops whole databases, so a
wrong target would destroy real data. Every database it touches therefore passes
:meth:`BenchGate.check` *before* any statement that writes:

* its name matches ``noca_bench_<lowercase>``;
* it is neither the developer database named by ``NOCA_DB_NAME`` nor the
  maintenance database of the admin connection;
* when it already exists, it carries the benchmark marker in its database comment
  -- a ``noca_bench_*`` database somebody created by hand is still refused.

The admin connection comes only from the explicit ``--admin-dsn``; the tool never
falls back to the application's ``NOCA_DB_*`` connection. A DSN carrying a password
is refused, so no credential reaches argv, logs or reports: libpq's own mechanisms
(``PGPASSWORD``, ``PGPASSFILE`` / ``~/.pgpass``) supply it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values

MARKER = "noca-badge-benchmark"
NAME_PATTERN = re.compile(r"^noca_bench_[a-z0-9_]{1,40}$")

# Environment variables a child process may inherit. Everything else -- Valkey,
# mail, storage, application secrets -- is dropped, so neither alembic nor the
# runner can reach a real queue, mailer or user even by accident.
_INHERITED = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "VIRTUAL_ENV", "PGSSLMODE", "PGPASSFILE")


class BenchSafetyError(RuntimeError):
    """Raised when a target fails a safety check; nothing has been written."""


class AdminConnection(Protocol):
    """The subset of an asyncpg connection the gate needs."""

    async def fetchrow(self, query: str, *args: Any) -> Any:
        """Run ``query`` and return its first row, or None."""


@dataclass(frozen=True)
class AdminTarget:
    """The explicit admin connection, without any credential.

    Attributes:
        user: PostgreSQL role.
        host: Server host.
        port: Server port.
        maintenance_db: Database the admin connection opens (never a benchmark target).
    """

    user: str
    host: str
    port: int
    maintenance_db: str

    def describe(self, database: str | None = None) -> str:
        """Return a credential-free ``user@host:port/db`` description."""
        return f"{self.user}@{self.host}:{self.port}/{database or self.maintenance_db}"


def parse_admin_dsn(dsn: str) -> AdminTarget:
    """Parse ``postgresql://user@host:port/maintenance_db``, refusing passwords.

    Args:
        dsn: The value of ``--admin-dsn``.

    Returns:
        The parsed target.

    Raises:
        BenchSafetyError: The DSN carries a password, query options, or misses a part.
    """
    parts = urlsplit(dsn)
    if parts.scheme not in ("postgresql", "postgres"):
        raise BenchSafetyError("--admin-dsn must be a postgresql:// URL")
    if parts.password is not None:
        raise BenchSafetyError(
            "--admin-dsn must not contain a password; use PGPASSWORD or ~/.pgpass (libpq's own mechanisms)"
        )
    if parts.query or parts.fragment:
        raise BenchSafetyError("--admin-dsn must not carry query options")
    database = unquote(parts.path.lstrip("/"))
    if not parts.username or not parts.hostname or not database:
        raise BenchSafetyError("--admin-dsn needs user, host and maintenance database: postgresql://user@host:port/db")
    return AdminTarget(unquote(parts.username), parts.hostname, parts.port or 5432, database)


def dev_database_name(env: Mapping[str, str] | None = None, env_file: Path | None = None) -> str | None:
    """Return the application's configured database name, to refuse it as a target.

    Read only for refusal: the tool never connects with it.

    Args:
        env: Environment mapping, defaulting to ``os.environ``.
        env_file: The repository ``.env``, consulted when the environment lacks it.

    Returns:
        ``NOCA_DB_NAME`` from the environment or ``.env``, or None.
    """
    source = os.environ if env is None else env
    if source.get("NOCA_DB_NAME"):
        return source["NOCA_DB_NAME"]
    path = env_file or Path(__file__).resolve().parents[2] / ".env"
    if path.is_file():
        value = dotenv_values(path).get("NOCA_DB_NAME")
        return value or None
    return None


def check_name(name: str, admin: AdminTarget, dev_name: str | None) -> None:
    """Apply the static part of the policy: pattern, dev database, maintenance database.

    Raises:
        BenchSafetyError: The name is not an acceptable benchmark database.
    """
    if not NAME_PATTERN.fullmatch(name):
        raise BenchSafetyError(f"refusing {name!r}: benchmark databases must match {NAME_PATTERN.pattern}")
    if dev_name is not None and name == dev_name:
        raise BenchSafetyError(f"refusing {name!r}: it is the configured application database (NOCA_DB_NAME)")
    if name == admin.maintenance_db:
        raise BenchSafetyError(f"refusing {name!r}: it is the admin connection's maintenance database")


class BenchGate:
    """The single gate every database operation passes before writing."""

    def __init__(self, admin: AdminTarget, dev_name: str | None) -> None:
        """Bind the gate to the admin target and the developer database name to refuse."""
        self.admin = admin
        self.dev_name = dev_name

    async def check(self, conn: AdminConnection, name: str, *, exists: bool) -> None:
        """Validate ``name`` before an operation that needs it to exist (or not).

        Args:
            conn: Admin connection; only catalogue SELECTs are issued here.
            name: Target database.
            exists: True for clone sources, runs, snapshots and drops (the database
                must exist and carry the marker); False for creation targets.

        Raises:
            BenchSafetyError: Any check failed.
        """
        check_name(name, self.admin, self.dev_name)
        row = await conn.fetchrow(
            "SELECT shobj_description(oid, 'pg_database') AS marker FROM pg_database WHERE datname = $1", name
        )
        if not exists:
            if row is not None:
                raise BenchSafetyError(f"refusing to create {name!r}: it already exists")
            return
        if row is None:
            raise BenchSafetyError(f"refusing {name!r}: it does not exist")
        if row["marker"] != MARKER:
            raise BenchSafetyError(f"refusing {name!r}: it exists without the {MARKER!r} marker comment")


def resolve_password(env: Mapping[str, str] | None = None, admin: AdminTarget | None = None) -> str | None:
    """Return the password libpq would use: ``PGPASSWORD``, else the passfile entry.

    Only child processes that build their own URL (alembic, the runner) need it;
    it travels in their environment, never in argv or output.
    """
    source = os.environ if env is None else env
    if source.get("PGPASSWORD"):
        return source["PGPASSWORD"]
    if admin is None:
        return None
    passfile = Path(source.get("PGPASSFILE") or Path(source.get("HOME", "~")).expanduser() / ".pgpass")
    if not passfile.is_file():
        return None
    for line in passfile.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        fields = re.split(r"(?<!\\):", line)
        if len(fields) != 5:
            continue
        host, port, _database, user, password = (field.replace("\\:", ":").replace("\\\\", "\\") for field in fields)
        if host in ("*", admin.host) and port in ("*", str(admin.port)) and user in ("*", admin.user):
            return password
    return None


def child_env(admin: AdminTarget, database: str, password: str | None, pythonpath: str | None) -> dict[str, str]:
    """Build a child environment from scratch, pointing ``NOCA_DB_*`` at ``database``.

    All five ``NOCA_DB_*`` variables are set explicitly: ``migrations/env.py`` loads
    the repository ``.env`` without overriding, so a missing one would silently be
    filled from the developer configuration.
    """
    env = {key: os.environ[key] for key in _INHERITED if key in os.environ}
    if password is not None:
        env["PGPASSWORD"] = password
    env.update(
        {
            "NOCA_DB_USER": admin.user,
            "NOCA_DB_PASSWORD": password or "",
            "NOCA_DB_SERVER": admin.host,
            "NOCA_DB_PORT": str(admin.port),
            "NOCA_DB_NAME": database,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    return env
