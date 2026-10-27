#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Safety of the badge benchmark: refusals happen before any write, and nothing leaks.

A fake admin connection records every statement, so "refused before writing"
is asserted as "only the catalogue SELECT was issued". The real-PostgreSQL side
of the same guarantees lives in ``test_badge_bench_postgresql.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.badge_bench import dbops, orchestrate
from scripts.badge_bench.procs import BENCH_PATH, REPO_ROOT
from scripts.badge_bench.safety import (
    MARKER,
    AdminTarget,
    BenchGate,
    BenchSafetyError,
    child_env,
    dev_database_name,
    parse_admin_dsn,
    resolve_password,
)

ADMIN = AdminTarget("bench", "localhost", 5432, "postgres")


class FakeAdmin:
    """Records statements; ``databases`` maps existing names to their comment."""

    def __init__(self, databases: dict[str, str | None]) -> None:
        self.databases = databases
        self.statements: list[str] = []

    async def fetchrow(self, query: str, *args: Any) -> Any:
        self.statements.append(query)
        name = args[0]
        return {"marker": self.databases[name]} if name in self.databases else None

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        return [{"datname": name, "marker": marker} for name, marker in sorted(self.databases.items())]

    async def execute(self, query: str, *args: Any) -> str:
        self.statements.append(query)
        return "OK"

    async def close(self) -> None:
        return None

    @property
    def writes(self) -> list[str]:
        return [s for s in self.statements if not s.lstrip().upper().startswith("SELECT")]


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://bench:secret@localhost/postgres",
        "postgresql://bench:@localhost/postgres",
        "mysql://bench@localhost/postgres",
        "postgresql://localhost/postgres",
        "postgresql://bench@localhost/",
        "postgresql://bench@localhost/postgres?password=secret",
    ],
)
def test_admin_dsn_refuses_passwords_and_incomplete_targets(dsn: str) -> None:
    """Credentials never travel in argv: a DSN with a password is refused."""
    with pytest.raises(BenchSafetyError):
        parse_admin_dsn(dsn)


def test_admin_dsn_parses_explicit_target() -> None:
    """A complete password-free DSN yields a credential-free description."""
    target = parse_admin_dsn("postgresql://bench@db.example:6543/postgres")
    assert target == AdminTarget("bench", "db.example", 6543, "postgres")
    assert target.describe("noca_bench_x") == "bench@db.example:6543/noca_bench_x"


@pytest.mark.parametrize(
    ("name", "databases"),
    [
        ("noca", {}),  # not the pattern (and the dev database)
        ("noca_bench_", {}),
        ("noca_bench_UPPER", {}),
        ("noca_bench_x; drop", {}),
        ("noca_bench_dev", {"noca_bench_dev": MARKER}),  # configured as NOCA_DB_NAME
        ("noca_bench_maint", {"noca_bench_maint": MARKER}),  # the admin maintenance database
        ("noca_bench_handmade", {"noca_bench_handmade": None}),  # exists without the marker
        ("noca_bench_other", {"noca_bench_other": "something else"}),
        ("noca_bench_missing", {}),  # must exist for a drop
    ],
)
async def test_drop_is_refused_without_any_write(name: str, databases: dict[str, str | None]) -> None:
    """Every refusal happens before a writing statement is issued."""
    gate = BenchGate(AdminTarget("bench", "localhost", 5432, "noca_bench_maint"), dev_name="noca_bench_dev")
    conn = FakeAdmin(databases)
    with pytest.raises(BenchSafetyError):
        await dbops.drop_database(conn, gate, name)
    assert conn.writes == []


@pytest.mark.parametrize("source", ["noca", "noca_bench_handmade", "noca_bench_missing", "noca_bench_dev"])
async def test_clone_validates_its_source_before_writing(source: str) -> None:
    """A valid destination never authorizes copying an unmarked or application database."""
    gate = BenchGate(ADMIN, dev_name="noca_bench_dev")
    conn = FakeAdmin({"noca": None, "noca_bench_handmade": None, "noca_bench_dev": MARKER})
    with pytest.raises(BenchSafetyError):
        await dbops.clone_database(conn, gate, source, "noca_bench_new_clone")
    assert conn.writes == []


async def test_clone_refuses_existing_destination() -> None:
    """Cloning never overwrites: an existing destination is refused, marked or not."""
    gate = BenchGate(ADMIN, dev_name=None)
    conn = FakeAdmin({"noca_bench_seed": MARKER, "noca_bench_clone": MARKER})
    with pytest.raises(BenchSafetyError):
        await dbops.clone_database(conn, gate, "noca_bench_seed", "noca_bench_clone")
    assert conn.writes == []


async def test_valid_clone_marks_the_copy() -> None:
    """A clone carries the marker, since TEMPLATE does not copy database comments."""
    gate = BenchGate(ADMIN, dev_name=None)
    conn = FakeAdmin({"noca_bench_seed": MARKER})
    await dbops.clone_database(conn, gate, "noca_bench_seed", "noca_bench_clone")
    assert conn.writes == [
        'CREATE DATABASE "noca_bench_clone" TEMPLATE "noca_bench_seed"',
        f"COMMENT ON DATABASE \"noca_bench_clone\" IS '{MARKER}'",
    ]


async def test_run_with_refused_source_starts_no_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused clone source stops the run before migration or the runner process."""
    conn = FakeAdmin({"noca_bench_handmade": None})
    (tmp_path / "noca_bench_handmade.generation.json").write_text(
        json.dumps({"now": "2026-09-30T00:00:00+00:00"}), encoding="utf-8"
    )

    async def fake_connect(*_: Any, **__: Any) -> FakeAdmin:
        return conn

    def forbidden(*_: Any, **__: Any) -> None:
        raise AssertionError("no child process may start")

    monkeypatch.setattr(dbops, "connect", fake_connect)
    monkeypatch.setattr(orchestrate, "run_alembic", forbidden)
    monkeypatch.setattr(orchestrate, "supervise", forbidden)
    bench = orchestrate.Bench(ADMIN, BenchGate(ADMIN, None), tmp_path)
    tree = orchestrate.Tree(REPO_ROOT, "0" * 40, ())
    with pytest.raises(BenchSafetyError):
        await orchestrate.run(
            bench,
            seed_db="noca_bench_handmade",
            tree=tree,
            label="refused",
            now=None,
            instrument="minimal",
            capture_sql=False,
            limits=orchestrate.Limits(),
            keep=False,
        )
    assert conn.writes == []


async def test_list_databases_never_offers_unmarked_lookalikes() -> None:
    """Cleanup candidates are only marked databases; lookalikes are reported."""
    gate = BenchGate(ADMIN, dev_name="noca_bench_dev")
    conn = FakeAdmin({"noca_bench_a": MARKER, "noca_bench_b": None, "noca_bench_dev": MARKER})
    marked, refused = await dbops.list_databases(conn, gate)
    assert marked == ["noca_bench_a"]
    assert refused == ["noca_bench_b", "noca_bench_dev"]


def test_child_env_is_built_from_scratch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Children get exactly the bench NOCA_DB_* values and none of the application's."""
    monkeypatch.setenv("NOCA_VALKEY_HOST", "valkey.internal")
    monkeypatch.setenv("NOCA_DB_NAME", "noca")
    monkeypatch.setenv("NOCA_SMTP_PASSWORD", "mail-secret")
    env = child_env(ADMIN, "noca_bench_x", "pw", "/tree:/bench")
    noca = {key: value for key, value in env.items() if key.startswith("NOCA_")}
    assert noca == {
        "NOCA_DB_USER": "bench",
        "NOCA_DB_PASSWORD": "pw",
        "NOCA_DB_SERVER": "localhost",
        "NOCA_DB_PORT": "5432",
        "NOCA_DB_NAME": "noca_bench_x",
    }
    assert env["PYTHONPATH"] == "/tree:/bench"
    assert "mail-secret" not in json.dumps(env)


def test_dev_database_name_comes_from_env_or_dotenv(tmp_path: Path) -> None:
    """The refused application database is read from the environment, else ``.env``."""
    env_file = tmp_path / ".env"
    env_file.write_text("NOCA_DB_NAME=from_file\n", encoding="utf-8")
    assert dev_database_name({"NOCA_DB_NAME": "from_env"}, env_file) == "from_env"
    assert dev_database_name({}, env_file) == "from_file"
    assert dev_database_name({}, tmp_path / "missing") is None


def test_password_comes_from_libpq_mechanisms(tmp_path: Path) -> None:
    """``PGPASSWORD`` wins; otherwise the matching passfile line is used."""
    passfile = tmp_path / "pgpass"
    passfile.write_text("otherhost:5432:*:bench:nope\nlocalhost:*:*:bench:pa\\:ss\n", encoding="utf-8")
    assert resolve_password({"PGPASSWORD": "env"}, ADMIN) == "env"
    assert resolve_password({"PGPASSFILE": str(passfile)}, ADMIN) == "pa:ss"
    assert resolve_password({"PGPASSFILE": str(tmp_path / "none")}, ADMIN) is None


def test_runner_imports_no_application_configuration() -> None:
    """The runner child loads the badge services only: no config, Valkey or mailer."""
    code = (
        "import sys; from badge_bench import runner; runner._verify_tree(__import__('pathlib').Path(sys.argv[1]));"
        "print(sorted(m for m in sys.modules if m.split('.')[0] in "
        "('arena', 'rating', 'web', 'mailer', 'autojudge', 'aiassistant', 'valkey', 'redis', 'smtplib')))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(REPO_ROOT)],
        cwd=REPO_ROOT,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": f"{REPO_ROOT}:{BENCH_PATH}"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "[]"


class _BusyAdmin(FakeAdmin):
    """Refuses a plain drop as if a client session were still connected."""

    async def execute(self, query: str, *args: Any) -> str:
        self.statements.append(query)
        if query.startswith("DROP DATABASE") and "FORCE" not in query:
            import asyncpg

            raise asyncpg.exceptions.ObjectInUseError("database is being accessed by other users")
        return "OK"


async def test_a_drop_tries_without_force_first() -> None:
    """A plain drop lets PostgreSQL stop autovacuum workers itself (PostgreSQL 18 refuses FORCE on them)."""
    gate = BenchGate(ADMIN, dev_name="noca_bench_dev")
    conn = FakeAdmin({"noca_bench_clone": MARKER})
    await dbops.drop_database(conn, gate, "noca_bench_clone")
    assert conn.writes == ['DROP DATABASE "noca_bench_clone"']


async def test_a_drop_forces_only_when_client_sessions_remain() -> None:
    gate = BenchGate(ADMIN, dev_name="noca_bench_dev")
    conn = _BusyAdmin({"noca_bench_clone": MARKER})
    await dbops.drop_database(conn, gate, "noca_bench_clone")
    assert conn.writes == ['DROP DATABASE "noca_bench_clone"', 'DROP DATABASE "noca_bench_clone" WITH (FORCE)']
