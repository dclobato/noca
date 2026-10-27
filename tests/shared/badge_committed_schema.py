#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A committed, private PostgreSQL schema for badge tests across connections (#323).

A pass that commits pages, and the locks it holds against other connections, can't
be tested inside one rolled-back transaction: the other connection must see what
was committed. :func:`committed_badge_engine` creates a schema with the whole
application metadata, commits it, and yields an engine whose every connection
reads and writes that schema first. The schema is dropped in ``finally``.

Follows the suite's "try, then skip" contract: an unreachable server, or a test
database behind the checkout's migrations, skips the test.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from arena.config import settings
from shared.db_schema import languages, metadata
from shared.db_schema.arena import arena_problem_solvers, arena_submission_judgments, arena_submissions
from shared.enumerations import JudgmentStatus, Verdict
from shared.services import arena_badge_pass_state
from tests.conftest import skip_unless_schema_at_head
from tests.shared.test_arena_new_badges_service import _new_problem, _new_user

_JUDGED = datetime(2026, 6, 22, 12, tzinfo=UTC)


# The language the shared submission helpers default to.
_LANGUAGE = {
    "id": "gcc-c17",
    "name": "C17",
    "icon": "c",
    "compile_image": "noca/judge-c:compile",
    "run_image": "noca/judge-c:run",
    "compile_cmd": ["gcc", "/sandbox/source.c"],
    "run_cmd": ["/sandbox/a.out"],
    "source_filename": "source.c",
    "artifact_path": "/sandbox/a.out",
    "artifact_is_source": False,
    "compile_timeout_s": 10.0,
}


@dataclass(frozen=True)
class CommittedSchema:
    """An engine bound to a private, committed schema.

    Attributes:
        engine: Every connection resolves unqualified names in ``schema`` first.
        schema: The schema's name.
    """

    engine: AsyncEngine
    schema: str


@pytest_asyncio.fixture
async def committed_badge_engine() -> AsyncIterator[CommittedSchema]:
    """Yield an engine over a fresh committed schema holding every application table."""
    schema = f"badge_commit_{uuid.uuid4().hex}"
    probe = create_async_engine(settings.db_url, poolclass=NullPool)
    # Never interpolate settings.db_url into output: it carries the password.
    safe_url = probe.url.render_as_string(hide_password=True)
    try:
        try:
            connection = await probe.connect()
        except Exception as exc:  # noqa: BLE001 -- any failure means "no server for this test"
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        try:
            await skip_unless_schema_at_head(connection, safe_url)
            async with connection.begin():
                await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
                # Index expressions cast to enum types by unqualified name.
                await connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", public')
                translated = await connection.execution_options(schema_translate_map={None: schema})
                await translated.run_sync(metadata.create_all)
                await translated.execute(languages.insert().values(**_LANGUAGE))
        finally:
            await connection.close()
    finally:
        await probe.dispose()

    engine = create_async_engine(
        settings.db_url,
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": f'"{schema}", public'}},
    )
    try:
        yield CommittedSchema(engine, schema)
    finally:
        await engine.dispose()
        cleanup = create_async_engine(settings.db_url, poolclass=NullPool)
        try:
            async with cleanup.begin() as connection:
                # A leaked transaction must fail the teardown, not hang the run.
                await connection.exec_driver_sql("SET LOCAL lock_timeout = '30s'")
                await connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            await cleanup.dispose()


async def seed(engine: AsyncEngine, build: object) -> object:
    """Run ``build(session)`` in one committed transaction and return its result."""
    async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
        return await build(session)  # type: ignore[operator]


async def accepted_submission(session: AsyncSession, when: datetime = _JUDGED, *, user_id: str | None = None) -> str:
    """Insert a user (unless given), a problem, and one accepted submission; return its id.

    The suite's submission helper is SQLite-only (``INSERT OR IGNORE``); this one
    runs on PostgreSQL.
    """
    user_id = user_id or await _new_user(session)
    problem_id = await _new_problem(session, user_id)
    submission_id = str(uuid.uuid4())
    await session.execute(
        arena_submissions.insert().values(
            id=submission_id,
            user_id=user_id,
            problem_id=problem_id,
            language_id=_LANGUAGE["id"],
            source_code="int main(){}",
            source_hash=submission_id,
            source_size_bytes=12,
            created_at=when,
        )
    )
    await session.execute(
        arena_submission_judgments.insert().values(
            id=str(uuid.uuid4()),
            submission_id=submission_id,
            status=JudgmentStatus.DONE.value,
            autojudge_verdict=Verdict.AC.value,
            final_verdict=Verdict.AC.value,
            finished_at=when,
            created_at=when,
        )
    )
    await session.execute(
        pg_insert(arena_problem_solvers)
        .values(problem_id=problem_id, user_id=user_id, solved_at=when)
        .on_conflict_do_nothing()
    )
    return submission_id


def pooled_engine(schema: str) -> AsyncEngine:
    """Return an engine over ``schema`` that pools one connection, as production pools.

    A ``NullPool`` closes each connection, which would end its backend and free any
    lock the cycle forgot to release; a pooled connection keeps it.
    """
    return create_async_engine(
        settings.db_url,
        pool_size=1,
        max_overflow=0,
        connect_args={"server_settings": {"search_path": f'"{schema}", public'}},
    )


@pytest.fixture
def private_cycle_lock(monkeypatch: pytest.MonkeyPatch) -> str:
    """Give this test its own cycle lock key and return it.

    Advisory locks are shared by the whole database, and parallel test workers
    share one database; any badge test that runs a pass takes the cycle lock.
    A private key keeps the lock tests from colliding with them.
    """
    key = f"{arena_badge_pass_state.CYCLE_LOCK_KEY}.test.{uuid.uuid4().hex}"
    monkeypatch.setattr(arena_badge_pass_state, "CYCLE_LOCK_KEY", key)
    return key
