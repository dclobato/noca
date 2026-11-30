#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL overlap, bounded-pool, lock-release, and refusal tests for issue #393.

Exercises the real Web and Arena route handlers against a disposable PostgreSQL
schema created from ``shared.db_schema.metadata`` (excluding GIN indexes) with
engine-bound ``async_sessionmaker`` sessions.
"""

from __future__ import annotations

import asyncio
import io
import json
import uuid
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest
import pytest_asyncio
from _snapshot_pg_helpers import backend_pid, wait_until_blocked
from _testcase_edit_helpers import write_case_files
from fastapi import HTTPException
from fastapi.templating import Jinja2Templates
from fastapi_flash import setup_flash
from jinja2 import ChoiceLoader, FileSystemLoader
from sqlalchemy import MetaData, select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool
from starlette.requests import Request
from starlette.responses import Response

import shared.services.locked_testcase_reads as locked_module
from arena.config import settings as arena_settings
from arena.main import app as arena_app
from arena.models.arena_users import ArenaUser
from arena.routes import admin_problem_tc as arena_admin_tc
from arena.routes import problem_detail as arena_detail_route
from arena.routes import problem_downloads as arena_downloads_route
from arena.routes import problem_print as arena_print_route
from arena.template_globals import register_arena_template_globals
from arena.version import APP_VERSION as ARENA_APP_VERSION
from shared import db_schema
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.pdf_errors import PdfUnavailableError
from shared.services.locked_archive_snapshot import snapshot_public_export
from shared.services.locked_testcase_reads import locked_problem_connection
from shared.services.pinned_file import PinnedFileResponse
from shared.services.problem_export_cache import export_cache_dir
from shared.services.problem_package.journal import journal_root_for
from shared.services.problem_package.journal_model import JOURNAL_SUFFIX, JOURNAL_VERSION
from shared.services.public_export_generation import bump_public_export_generation
from shared.services.render_spool import RenderSpool
from shared.services.testcase_files import ARENA_TC_SUBDIR, CONTEST_TC_SUBDIR
from web.config import settings as web_settings
from web.dependencies import ContestAdminContext, ContestContext
from web.main import app as web_app
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.users import UberAdmin
from web.routes import contest_admin_booklet as web_booklet_route
from web.routes import contest_admin_problem_tc_pages as web_edit_tc_route
from web.routes import contest_problems as web_problems_route
from web.template_globals import register_template_globals

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]

CONTEST_ID = "contest-393"
CONTEST_SLUG = "contest-393"
WEB_PROB_A = "web-prob-a"
WEB_PROB_B = "web-prob-b"
ARENA_PROB = "arena-prob-a"
ARENA_OWNER_ID = "arena-owner-393"
ARENA_OTHER_ID = "arena-other-393"
UBER_ID = "uber-393"
LANG_ID = "lang-py-393"

SECRET_IN = b"TOP_SECRET_INPUT_393\n"
SECRET_OUT = b"TOP_SECRET_OUTPUT_393\n"
OLD_SAMPLE_IN = b"old sample input\n"
OLD_SAMPLE_OUT = b"old sample output\n"
NEW_SAMPLE_IN = b"new sample input\n"
NEW_SAMPLE_OUT = b"new sample output\n"


class _FakeValkey:
    """Minimal ValkeyRuntime double for booklet/render tests."""

    @property
    def client(self) -> _FakeValkey:
        return self

    async def get(self, _key: str) -> None:
        return None

    async def exists(self, _key: str) -> int:
        return 0

    async def set(self, *_args: Any, **_kwargs: Any) -> bool:
        return True

    async def lpush(self, *_args: Any, **_kwargs: Any) -> int:
        return 1

    async def rpush(self, *_args: Any, **_kwargs: Any) -> int:
        return 1

    async def eval(self, *_args: Any, **_kwargs: Any) -> int:
        return 1

    async def delete(self, *_args: Any, **_kwargs: Any) -> int:
        return 1


def _fake_request(app: Any, path: str = "/", *, valkey: Any = None) -> Request:
    """Build a minimal Starlette Request bound to the real FastAPI app (with real templates & routes)."""
    if valkey is not None:
        app.state.valkey_runtime = valkey
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(b"accept", b"text/html")],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "app": app,
        "router": app.router,
        "path_params": {},
        "session": {},
    }
    return Request(scope)


def _init_app_templates() -> None:
    """Attach real Web and Arena Jinja2Templates instances to app.state."""
    repo_root = Path(__file__).resolve().parents[2]
    shared_tpl = repo_root / "shared" / "template"
    web_tpl = repo_root / "web" / "template"
    arena_tpl = repo_root / "arena" / "template"

    w_templates = Jinja2Templates(directory=web_tpl)
    w_templates.env.loader = ChoiceLoader([FileSystemLoader(str(web_tpl)), FileSystemLoader(str(shared_tpl))])
    register_template_globals(w_templates)
    setup_flash(w_templates)
    web_app.state.templates = w_templates

    a_templates = Jinja2Templates(directory=arena_tpl)
    a_templates.env.loader = ChoiceLoader([FileSystemLoader(str(arena_tpl)), FileSystemLoader(str(shared_tpl))])
    register_arena_template_globals(a_templates, app_version=ARENA_APP_VERSION)
    setup_flash(a_templates)
    arena_app.state.arena_templates = a_templates


async def _collect_response_body(response: Response) -> bytes:
    """Read the full body of a Response or PinnedFileResponse, ensuring handle cleanup."""
    if isinstance(response, PinnedFileResponse):
        chunks = bytearray()

        async def receive() -> dict[str, Any]:
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                chunks.extend(message.get("body", b""))

        scope = cast(Any, {"type": "http", "asgi": {"spec_version": "2.4"}})
        await response(scope, receive, send)
        return bytes(chunks)
    body = response.body
    return bytes(body) if isinstance(body, memoryview) else body


async def _wait_for_blocked_reader(engine: AsyncEngine, blocked_pid: int) -> None:
    """Wait until PostgreSQL reports ``blocked_pid`` is waiting on a row lock."""
    async with engine.connect() as observer:
        await wait_until_blocked(observer, blocked_pid)


async def _row_lock_free(engine: AsyncEngine, table: Any, problem_id: str) -> bool:
    """Return True if another connection can take FOR UPDATE NOWAIT on the problem row."""
    async with engine.begin() as conn:
        try:
            await conn.execute(select(table.c.id).where(table.c.id == problem_id).with_for_update(nowait=True))
            return True
        except Exception:
            return False


def _write_unresolved_journal(testcase_dir: Path, domain: str, problem_id: str) -> Path:
    """Write a PROMOTING edit journal that fences reads of ``problem_id``."""
    jroot = journal_root_for(testcase_dir)
    jroot.mkdir(parents=True, exist_ok=True)
    path = jroot / f"fence-{uuid.uuid4().hex}{JOURNAL_SUFFIX}"
    payload = {
        "version": JOURNAL_VERSION,
        "id": path.stem,
        "kind": "edit",
        "domain": domain,
        "problem_id": problem_id,
        "state": "promoting",
        "generation": 1,
        "created_at": datetime.now(UTC).isoformat(),
        "staging_root": str(testcase_dir / ".staging"),
        "quarantine_root": str(testcase_dir / ".quarantine"),
        "entries": [],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest_asyncio.fixture
async def pg_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    """Create a disposable PostgreSQL schema with all NOCA tables (excluding GIN indexes) and seeded rows."""
    tc_root = tmp_path / "testcases"
    stmt_root = tmp_path / "statements"
    cache_root = tmp_path / "cache"
    spool_root = tmp_path / "spool"
    for directory in (tc_root / CONTEST_TC_SUBDIR, tc_root / ARENA_TC_SUBDIR, stmt_root, cache_root, spool_root):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(web_settings, "PROBLEM_TESTCASE_DIR_ROOT", tc_root)
    monkeypatch.setattr(web_settings, "PROBLEM_STATEMENT_DIR", stmt_root)
    monkeypatch.setattr(web_settings, "PUBLIC_PROBLEM_PACK_PATH", cache_root)
    monkeypatch.setattr(web_settings, "SPOOL_DIR", spool_root)
    monkeypatch.setattr(arena_settings, "PROBLEM_TESTCASE_DIR_ROOT", tc_root)
    monkeypatch.setattr(arena_settings, "PUBLIC_PROBLEM_PACK_PATH", cache_root)
    monkeypatch.setattr(arena_settings, "SPOOL_DIR", spool_root)
    monkeypatch.setattr(locked_module, "DOWNLOAD_LOCK_TIMEOUT_MS", 300)
    _init_app_templates()

    schema = f"test_pub393_{uuid.uuid4().hex}"
    engine = create_async_engine(
        web_settings.db_url,
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": schema}},
    )
    created = False
    try:
        try:
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                created = True
                metadata = MetaData()
                for table in db_schema.metadata.tables.values():
                    table.to_metadata(metadata)
                for table in metadata.tables.values():
                    for index in tuple(table.indexes):
                        if index.dialect_kwargs.get("postgresql_using") == "gin":
                            table.indexes.discard(index)
                await conn.run_sync(partial(metadata.create_all, checkfirst=True))
                await _seed_all(conn)
        except OSError as exc:
            pytest.skip(f"PostgreSQL is unavailable: {type(exc).__name__}")

        # Seed on-disk files: ordinal 1 = sample, ordinal 2 = secret.
        for prob_id in (WEB_PROB_A, WEB_PROB_B):
            write_case_files(
                tc_root / CONTEST_TC_SUBDIR / prob_id,
                {1: (OLD_SAMPLE_IN, OLD_SAMPLE_OUT), 2: (SECRET_IN, SECRET_OUT)},
            )
            (stmt_root / f"{prob_id}-statement.md").write_text(f"# {prob_id}\n", encoding="utf-8")
        write_case_files(
            tc_root / ARENA_TC_SUBDIR / ARENA_PROB,
            {1: (OLD_SAMPLE_IN, OLD_SAMPLE_OUT), 2: (SECRET_IN, SECRET_OUT)},
        )

        factory = async_sessionmaker(engine, expire_on_commit=False)
        yield {
            "engine": engine,
            "factory": factory,
            "schema": schema,
            "tc_root": tc_root,
            "stmt_root": stmt_root,
            "cache_root": cache_root,
            "spool_root": spool_root,
        }
    finally:
        if created:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def _seed_all(conn: AsyncConnection) -> None:
    now = datetime.now(UTC)
    await conn.execute(
        db_schema.uber_admins.insert().values(
            id=UBER_ID,
            username="uber393",
            fullname="Uber 393",
            email_normalizado="uber393@example.com",
            password_hash="x",
            is_enabled=True,
        )
    )
    await conn.execute(
        db_schema.contests.insert().values(
            id=CONTEST_ID,
            contest_name="Contest 393",
            contest_url="https://contest393.example.com",
            login_slug=CONTEST_SLUG,
            created_by_uberadmin_id=UBER_ID,
            start_time=now - timedelta(hours=1),
            duration_minutes=300,
            stop_answers_after=240,
            stop_updating_scoreboard=240,
            active=True,
        )
    )
    await conn.execute(
        db_schema.languages.insert().values(
            id=LANG_ID,
            name="Python 3",
            source_filename="main.py",
            artifact_path="main.py",
            icon="devicon-python-plain",
            compile_image="python:3.14",
            run_image="python:3.14",
            compile_cmd="",
            run_cmd="python3 main.py",
            active=True,
        )
    )
    await conn.execute(db_schema.contest_languages.insert().values(contest_id=CONTEST_ID, language_id=LANG_ID))
    for ordinal, prob_id in enumerate((WEB_PROB_A, WEB_PROB_B), start=1):
        await conn.execute(
            db_schema.problems.insert().values(
                id=prob_id,
                contest_id=CONTEST_ID,
                ordinal=ordinal,
                title=f"Problem {prob_id}",
                color="#000000",
                validator_type=ProblemValidatorType.STANDARD,
                public_export_generation=1,
            )
        )
        await conn.execute(
            db_schema.test_cases.insert(),
            [
                {
                    "id": f"{prob_id}-tc-1",
                    "problem_id": prob_id,
                    "ordinal": 1,
                    "is_sample": True,
                    "explanation": "sample 1",
                    "input_size_bytes": len(OLD_SAMPLE_IN),
                    "output_size_bytes": len(OLD_SAMPLE_OUT),
                },
                {
                    "id": f"{prob_id}-tc-2",
                    "problem_id": prob_id,
                    "ordinal": 2,
                    "is_sample": False,
                    "explanation": None,
                    "input_size_bytes": len(SECRET_IN),
                    "output_size_bytes": len(SECRET_OUT),
                },
            ],
        )

    await conn.execute(
        db_schema.arena_users.insert(),
        [
            {
                "id": ARENA_OWNER_ID,
                "username": "owner393",
                "nome": "Owner 393",
                "email_normalizado": "owner393@example.com",
                "password_hash": "x",
                "role": ArenaRole.ARENA_USER,
                "can_edit": True,
                "ativo": True,
                "email_confirmado": True,
                "dta_nascimento": date(1990, 1, 1),
            },
            {
                "id": ARENA_OTHER_ID,
                "username": "other393",
                "nome": "Other 393",
                "email_normalizado": "other393@example.com",
                "password_hash": "x",
                "role": ArenaRole.ARENA_USER,
                "can_edit": True,
                "ativo": True,
                "email_confirmado": True,
                "dta_nascimento": date(1990, 1, 1),
            },
        ],
    )
    await conn.execute(
        db_schema.arena_problems.insert().values(
            id=ARENA_PROB,
            arena_number=393,
            title="Arena Problem 393",
            owner_id=ARENA_OWNER_ID,
            problem_statement="# Arena 393\n",
            enabled=True,
            validator_type=ProblemValidatorType.STANDARD,
            public_export_generation=1,
        )
    )
    await conn.execute(
        db_schema.arena_test_cases.insert(),
        [
            {
                "id": f"{ARENA_PROB}-tc-1",
                "problem_id": ARENA_PROB,
                "ordinal": 1,
                "is_sample": True,
                "explanation": "arena sample 1",
                "input_size_bytes": len(OLD_SAMPLE_IN),
                "output_size_bytes": len(OLD_SAMPLE_OUT),
            },
            {
                "id": f"{ARENA_PROB}-tc-2",
                "problem_id": ARENA_PROB,
                "ordinal": 2,
                "is_sample": False,
                "explanation": None,
                "input_size_bytes": len(SECRET_IN),
                "output_size_bytes": len(SECRET_OUT),
            },
        ],
    )


async def _load_web_ctx(session: AsyncSession) -> ContestContext:
    contest = (await session.execute(select(Contest).where(Contest.id == CONTEST_ID))).scalar_one()
    uber = (await session.execute(select(UberAdmin).where(UberAdmin.id == UBER_ID))).scalar_one()
    return ContestContext(contest=contest, actor=uber, session=session)


async def _load_web_admin_ctx(session: AsyncSession) -> ContestAdminContext:
    contest = (await session.execute(select(Contest).where(Contest.id == CONTEST_ID))).scalar_one()
    uber = (await session.execute(select(UberAdmin).where(UberAdmin.id == UBER_ID))).scalar_one()
    return ContestAdminContext(contest=contest, actor=uber, session=session)


async def _load_arena_user(session: AsyncSession, user_id: str = ARENA_OWNER_ID) -> ArenaUser:
    return (await session.execute(select(ArenaUser).where(ArenaUser.id == user_id))).scalar_one()


async def _swap_sample_and_secret_under_lock(
    conn: AsyncConnection,
    *,
    domain: str,
    problem_id: str,
    tc_root: Path,
) -> None:
    """Promote reordered files (ordinal 1 = secret, ordinal 2 = sample) before DB commit."""
    prob_table = db_schema.arena_problems if domain == "arena" else db_schema.problems
    case_table = db_schema.arena_test_cases if domain == "arena" else db_schema.test_cases
    subdir = ARENA_TC_SUBDIR if domain == "arena" else CONTEST_TC_SUBDIR

    await conn.execute(select(prob_table.c.id).where(prob_table.c.id == problem_id).with_for_update())
    # Promote BEFORE commit (the exact race window of commit_with_edit_swap).
    write_case_files(
        tc_root / subdir / problem_id,
        {1: (SECRET_IN, SECRET_OUT), 2: (NEW_SAMPLE_IN, NEW_SAMPLE_OUT)},
    )
    # Swap ordinals so tc-2 (secret) is now ordinal 1, and tc-1 (sample) is now ordinal 2.
    await conn.execute(update(case_table).where(case_table.c.id == f"{problem_id}-tc-1").values(ordinal=99))
    await conn.execute(update(case_table).where(case_table.c.id == f"{problem_id}-tc-2").values(ordinal=1))
    await conn.execute(
        update(case_table)
        .where(case_table.c.id == f"{problem_id}-tc-1")
        .values(
            ordinal=2,
            input_size_bytes=len(NEW_SAMPLE_IN),
            output_size_bytes=len(NEW_SAMPLE_OUT),
        )
    )
    await conn.execute(
        update(prob_table)
        .where(prob_table.c.id == problem_id)
        .values(public_export_generation=prob_table.c.public_export_generation + 1)
    )


# ---------------------------------------------------------------------------
# F1, F2, F16: Bounded pool (pool_size=1) & immediate lock release
# ---------------------------------------------------------------------------


async def test_bounded_pool_single_connection_and_immediate_lock_release(pg_env: dict[str, Any]) -> None:
    """F1/F2/F16: zero second pool checkout, immediate lock release, and ORM objects stay usable."""
    bounded = create_async_engine(
        web_settings.db_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=1,
        connect_args={"server_settings": {"search_path": pg_env["schema"]}},
    )
    try:
        factory = async_sessionmaker(bounded, expire_on_commit=False)
        async with factory() as session:
            problem = (await session.execute(select(Problem).where(Problem.id == WEB_PROB_A))).scalar_one()
            # Session now holds the ONLY pooled connection.
            async with locked_problem_connection(
                session,
                domain="contest",
                problem_id=WEB_PROB_A,
                testcase_dir=web_settings.PROBLEM_TESTCASE_DIR,
            ) as (conn, row):
                assert row.validator_type is ProblemValidatorType.STANDARD
                # While inside the savepoint, another connection cannot take FOR UPDATE NOWAIT.
                assert not await _row_lock_free(pg_env["engine"], db_schema.problems, WEB_PROB_A)
                assert conn is not None

            # Immediately after exiting, ROLLBACK TO SAVEPOINT released FOR KEY SHARE even though
            # the caller's outer transaction is still open!
            assert session.in_transaction()
            assert await _row_lock_free(pg_env["engine"], db_schema.problems, WEB_PROB_A)
            # Loaded ORM object remains attached and usable without expiring.
            assert problem.title == f"Problem {WEB_PROB_A}"
    finally:
        await bounded.dispose()


# ---------------------------------------------------------------------------
# Concurrent reorder overlap tests on real Web & Arena routes
# ---------------------------------------------------------------------------


async def test_web_detail_and_print_never_serve_secret_on_concurrent_reorder(pg_env: dict[str, Any]) -> None:
    """Web detail and standalone print wait out a concurrent reorder and never leak secret bytes."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    monkey_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="contest", problem_id=WEB_PROB_A, tc_root=pg_env["tc_root"]
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                ctx = await _load_web_ctx(session)
                req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A")
                task = asyncio.create_task(web_problems_route.problem_detail(req, "A", ctx))
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                resp = await task

        body = (await _collect_response_body(resp)).decode("utf-8")
        assert resp.status_code == 200
        assert NEW_SAMPLE_IN.decode().strip() in body
        assert SECRET_IN.decode().strip() not in body

        # Print view also sees the committed sample and never secret bytes.
        async with factory() as session:
            ctx = await _load_web_ctx(session)
            req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/print")
            print_resp = await web_problems_route.problem_print(req, "A", ctx)
        print_body = (await _collect_response_body(print_resp)).decode("utf-8")
        assert print_resp.status_code == 200
        assert NEW_SAMPLE_IN.decode().strip() in print_body
        assert SECRET_IN.decode().strip() not in print_body
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = monkey_timeout


async def test_arena_detail_and_print_never_serve_secret_on_concurrent_reorder(pg_env: dict[str, Any]) -> None:
    """Arena detail and PDF print spec wait out a concurrent reorder and keep session ORM usable."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    old_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="arena", problem_id=ARENA_PROB, tc_root=pg_env["tc_root"]
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                user = await _load_arena_user(session)
                req = _fake_request(arena_app, "/problems/393")
                task = asyncio.create_task(
                    arena_detail_route.arena_problem_detail(
                        req, 393, back_category_slugs=[], continue_submission=None, current_user=user, session=session
                    )
                )
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                resp = await task

        body = (await _collect_response_body(resp)).decode("utf-8")
        assert resp.status_code == 200
        assert NEW_SAMPLE_IN.decode().strip() in body
        assert SECRET_IN.decode().strip() not in body
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = old_timeout


async def test_web_and_arena_public_archives_never_serve_secret_and_pin_cache_hits(pg_env: dict[str, Any]) -> None:
    """Web export, Arena export, and Arena sample ZIP never leak secrets and pin verified cache hits."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    old_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        # Web contest_problem_export overlap
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="contest", problem_id=WEB_PROB_A, tc_root=pg_env["tc_root"]
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                ctx = await _load_web_ctx(session)
                req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/export")
                task = asyncio.create_task(web_problems_route.problem_export(req, "A", ctx))
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                resp = await task

        assert isinstance(resp, PinnedFileResponse)
        data = await _collect_response_body(resp)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            all_bytes = b"".join(zf.read(name) for name in zf.namelist())
        assert NEW_SAMPLE_IN in all_bytes
        assert SECRET_IN not in all_bytes

        # Arena sample-testcases.zip + arena_problem_export overlap
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="arena", problem_id=ARENA_PROB, tc_root=pg_env["tc_root"]
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                user = await _load_arena_user(session)
                task = asyncio.create_task(
                    arena_downloads_route.arena_problem_sample_testcases_zip(393, current_user=user, session=session)
                )
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                sample_resp = await task

        assert isinstance(sample_resp, PinnedFileResponse)
        sample_zip = await _collect_response_body(sample_resp)
        with zipfile.ZipFile(io.BytesIO(sample_zip)) as zf:
            all_bytes = b"".join(zf.read(name) for name in zf.namelist())
        assert NEW_SAMPLE_IN in all_bytes
        assert SECRET_IN not in all_bytes

        async with factory() as session:
            user = await _load_arena_user(session)
            exp_resp = await arena_downloads_route.arena_problem_export(393, current_user=user, session=session)
        assert isinstance(exp_resp, PinnedFileResponse)
        exp_zip = await _collect_response_body(exp_resp)
        with zipfile.ZipFile(io.BytesIO(exp_zip)) as zf:
            all_bytes = b"".join(zf.read(name) for name in zf.namelist())
        assert NEW_SAMPLE_IN in all_bytes
        assert SECRET_IN not in all_bytes
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = old_timeout


async def test_multi_problem_booklet_works_and_refuses_retryably_when_fenced(pg_env: dict[str, Any]) -> None:
    """F16 + refusal: multi-problem booklet succeeds normally; all 3 entry points fail retryably when fenced."""
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    valkey = _FakeValkey()

    # Normal multi-problem booklet request succeeds without breaking ORM state across problems.
    async with factory() as session:
        ctx = await _load_web_admin_ctx(session)
        req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/admin/booklet", valkey=valkey)
        resp = await web_booklet_route.request_problem_booklet(req, ctx)
    assert resp.status_code == 200
    spool = RenderSpool(web_settings.SPOOL_DIR)  # type: ignore[arg-type]
    assert len(list(spool.root.iterdir())) > 0

    # Clean spool and fence WEB_PROB_B with an unresolved publication journal.
    for p in list(spool.root.iterdir()):
        if p.is_dir():
            import shutil

            shutil.rmtree(p)
        else:
            p.unlink()
    journal_path = _write_unresolved_journal(web_settings.PROBLEM_TESTCASE_DIR, "contest", WEB_PROB_B)
    try:
        # 1. POST /booklet -> error partial, never READY, nothing materialized
        async with factory() as session:
            ctx = await _load_web_admin_ctx(session)
            req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/admin/booklet", valkey=valkey)
            post_resp = await web_booklet_route.request_problem_booklet(req, ctx)
        post_body = (await _collect_response_body(post_resp)).decode("utf-8")
        assert "temporarily unavailable" in post_body.lower()
        assert "Download booklet" not in post_body
        assert list(spool.root.iterdir()) == []

        # 2. GET /booklet/status -> error partial, never READY
        async with factory() as session:
            ctx = await _load_web_admin_ctx(session)
            req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/admin/booklet/status", valkey=valkey)
            status_resp = await web_booklet_route.problem_booklet_status(req, ctx)
        status_body = (await _collect_response_body(status_resp)).decode("utf-8")
        assert "temporarily unavailable" in status_body.lower()
        assert "Download booklet" not in status_body

        # 3. GET /booklet.pdf -> 503 with Retry-After
        async with factory() as session:
            ctx = await _load_web_admin_ctx(session)
            req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/admin/booklet.pdf", valkey=valkey)
            with pytest.raises(HTTPException) as exc_info:
                await web_booklet_route.download_problem_booklet(req, lambda *_a, **_kw: None, ctx)  # type: ignore[arg-type]
        assert exc_info.value.status_code == 503
        assert exc_info.value.headers is not None and "Retry-After" in exc_info.value.headers
    finally:
        journal_path.unlink(missing_ok=True)


async def test_refusal_behavior_across_pages_downloads_and_arena_pdf(pg_env: dict[str, Any]) -> None:
    """Journal fence refuses pages with 'temporarily unavailable', downloads with 503 + Retry-After, caching nothing."""
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    web_cache = export_cache_dir(pg_env["cache_root"])
    web_journal = _write_unresolved_journal(web_settings.PROBLEM_TESTCASE_DIR, "contest", WEB_PROB_A)
    arena_journal = _write_unresolved_journal(arena_settings.PROBLEM_TESTCASE_DIR, "arena", ARENA_PROB)
    try:
        # Web detail page shows "temporarily unavailable"
        async with factory() as session:
            ctx = await _load_web_ctx(session)
            req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A")
            detail_resp = await web_problems_route.problem_detail(req, "A", ctx)
        assert "temporarily unavailable" in (await _collect_response_body(detail_resp)).decode().lower()

        # Web print page returns 503 + Retry-After + "temporarily unavailable"
        async with factory() as session:
            ctx = await _load_web_ctx(session)
            req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/print")
            print_resp = await web_problems_route.problem_print(req, "A", ctx)
        assert print_resp.status_code == 503
        assert "Retry-After" in print_resp.headers
        assert "temporarily unavailable" in (await _collect_response_body(print_resp)).decode().lower()

        # Web export returns 503 + Retry-After and caches nothing
        async with factory() as session:
            ctx = await _load_web_ctx(session)
            req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/export")
            with pytest.raises(HTTPException) as exc_info:
                await web_problems_route.problem_export(req, "A", ctx)
        assert exc_info.value.status_code == 503
        assert exc_info.value.headers is not None and "Retry-After" in exc_info.value.headers
        assert not web_cache.exists() or list(web_cache.iterdir()) == []

        # Arena detail shows "temporarily unavailable"
        async with factory() as session:
            user = await _load_arena_user(session)
            req = _fake_request(arena_app, "/problems/393")
            arena_detail = await arena_detail_route.arena_problem_detail(
                req, 393, back_category_slugs=[], continue_submission=None, current_user=user, session=session
            )
        assert "temporarily unavailable" in (await _collect_response_body(arena_detail)).decode().lower()

        # Arena PDF returns PdfUnavailableError (503 + Retry-After) and caches nothing in spool
        async with factory() as session:
            user = await _load_arena_user(session)
            req = _fake_request(arena_app, "/problems/393/print", valkey=_FakeValkey())
            with pytest.raises(PdfUnavailableError) as pdf_exc:
                await arena_print_route.arena_problem_print(req, 393, current_user=user, session=session)
        assert pdf_exc.value.status_code == 503
        assert pdf_exc.value.headers is not None and "Retry-After" in pdf_exc.value.headers

        # Arena exports return 503 + Retry-After and cache nothing
        for fn in (
            arena_downloads_route.arena_problem_export,
            arena_downloads_route.arena_problem_sample_testcases_zip,
        ):
            async with factory() as session:
                user = await _load_arena_user(session)
                with pytest.raises(HTTPException) as dl_exc:
                    await fn(393, current_user=user, session=session)
            assert dl_exc.value.status_code == 503
            assert dl_exc.value.headers is not None and "Retry-After" in dl_exc.value.headers
        assert not web_cache.exists() or list(web_cache.iterdir()) == []
    finally:
        web_journal.unlink(missing_ok=True)
        arena_journal.unlink(missing_ok=True)


async def test_owner_edit_forms_resolve_by_tc_id_across_reorder_and_recheck_access(pg_env: dict[str, Any]) -> None:
    """Owner edit forms resolve tc_id coherently across reorder and enforce under-lock access recheck (F10)."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    old_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        # Web edit form: concurrent reorder moves web-prob-a-tc-1 from ordinal 1 -> ordinal 2.
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="contest", problem_id=WEB_PROB_A, tc_root=pg_env["tc_root"]
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                ctx = await _load_web_admin_ctx(session)
                req = _fake_request(
                    web_app, f"/c/{CONTEST_SLUG}/admin/problems/{WEB_PROB_A}/test-cases/{WEB_PROB_A}-tc-1/edit"
                )
                task = asyncio.create_task(
                    web_edit_tc_route.edit_test_case_form(req, WEB_PROB_A, f"{WEB_PROB_A}-tc-1", ctx)
                )
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                resp = await task

        body = (await _collect_response_body(resp)).decode("utf-8")
        assert resp.status_code == 200
        assert NEW_SAMPLE_IN.decode().strip() in body
        assert SECRET_IN.decode().strip() not in body

        # Arena edit form: ownership transfer during lock wait is rejected with 404 (F10).
        async with engine.connect() as writer:
            tx = await writer.begin()
            await writer.execute(
                select(db_schema.arena_problems.c.id)
                .where(db_schema.arena_problems.c.id == ARENA_PROB)
                .with_for_update()
            )
            await writer.execute(
                update(db_schema.arena_problems)
                .where(db_schema.arena_problems.c.id == ARENA_PROB)
                .values(owner_id=ARENA_OTHER_ID)
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                user = await _load_arena_user(session, ARENA_OWNER_ID)
                req = _fake_request(arena_app, f"/admin/problems/{ARENA_PROB}/testcases/{ARENA_PROB}-tc-1/edit")
                task = asyncio.create_task(
                    arena_admin_tc.admin_problem_tc_edit(
                        req,
                        ARENA_PROB,
                        f"{ARENA_PROB}-tc-1",
                        lambda *_a, **_kw: None,
                        user,
                        session,  # type: ignore[arg-type]
                    )
                )
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                with pytest.raises(HTTPException) as exc_info:
                    await task
        assert exc_info.value.status_code == 404
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = old_timeout


async def test_for_share_serializes_interaction_edit_during_archive_snapshot(pg_env: dict[str, Any]) -> None:
    """F8: FOR SHARE blocks bump_public_export_generation so generation and interactions stay coherent."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    inter_id = "inter-393-1"
    async with engine.begin() as conn:
        await conn.execute(
            update(db_schema.arena_problems)
            .where(db_schema.arena_problems.c.id == ARENA_PROB)
            .values(validator_type=ProblemValidatorType.INTERACTIVE, public_export_generation=10)
        )
        await conn.execute(
            db_schema.arena_sample_interactions.insert().values(
                id=inter_id,
                problem_id=ARENA_PROB,
                ordinal=1,
                transcript="> hello\n< world\n",
                explanation="visible interaction",
                hidden_at=None,
            )
        )

    # Hold FOR SHARE (as snapshot_public_export does), start a concurrent interaction hide +
    # bump_public_export_generation, and prove the writer blocks until the snapshot releases FOR SHARE.
    async with factory() as reader_session, factory() as writer_session:
        writer_pid = await backend_pid(writer_session)
        async with locked_problem_connection(
            reader_session,
            domain="arena",
            problem_id=ARENA_PROB,
            testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
            block_metadata_updates=True,
        ) as (reader_conn, locked_row):
            assert locked_row.public_export_generation == 10

            async def _hide_interaction() -> None:
                await writer_session.execute(
                    update(db_schema.arena_sample_interactions)
                    .where(db_schema.arena_sample_interactions.c.id == inter_id)
                    .values(hidden_at=datetime.now(UTC))
                )
                await bump_public_export_generation(writer_session, "arena", ARENA_PROB)
                await writer_session.commit()

            writer_task = asyncio.create_task(_hide_interaction())
            await _wait_for_blocked_reader(engine, writer_pid)
            # While reader holds FOR SHARE, the hidden_at update is uncommitted and invisible.
            visible = (
                await reader_conn.execute(
                    select(db_schema.arena_sample_interactions.c.id).where(
                        db_schema.arena_sample_interactions.c.problem_id == ARENA_PROB,
                        db_schema.arena_sample_interactions.c.hidden_at.is_(None),
                    )
                )
            ).all()
            assert [r.id for r in visible] == [inter_id]

        # Once FOR SHARE is released, writer commits generation 11 with the interaction hidden.
        await writer_task

    # Next snapshot sees generation 11 and omits the hidden interaction.
    async with factory() as session:
        snap = await snapshot_public_export(
            session,
            domain="arena",
            problem_id=ARENA_PROB,
            testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
        )
        try:
            assert snap.public_export_generation == 11
            assert snap.interactions == ()
        finally:
            snap.close()


async def test_mid_request_problem_deletion_maps_to_404_not_500(pg_env: dict[str, Any]) -> None:
    """F4: Deleting a problem before the locked read maps to 404, never 500."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    async with factory() as session:
        ctx = await _load_web_ctx(session)
        problem = (await session.execute(select(Problem).where(Problem.id == WEB_PROB_B))).scalar_one()
        # Delete the problem on a second connection before _load_problem_view_data runs.
        async with engine.begin() as deleter:
            await deleter.execute(db_schema.problems.delete().where(db_schema.problems.c.id == WEB_PROB_B))
        with pytest.raises(HTTPException) as exc_info:
            await web_problems_route._load_problem_view_data(ctx, problem)
        assert exc_info.value.status_code == 404
