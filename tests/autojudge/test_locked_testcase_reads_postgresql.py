#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The owner reference download against an editor action in flight, on real PostgreSQL (#13).

An editor action promotes its directory before it commits. The owner's reference
download, in both modules, decides and opens under ``FOR KEY SHARE`` on the
problem row, so it waits the action out and acts on what it committed: a
download by id serves that case's file wherever a reorder moved it. A file
opened under the lock keeps serving its bytes after a later promotion, and the
handle is closed however the stream ends. Access decided before the wait is
decided again under the lock: an Arena problem transferred to another owner
while the request waited answers ``404``.

The tests share the judge snapshot tests' disposable schema.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, cast

import pytest
from _snapshot_pg_helpers import ARENA, PROBLEM, backend_pid, wait_until_blocked
from _testcase_edit_helpers import domain_case_root
from fastapi import HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from starlette.requests import ClientDisconnect
from starlette.responses import Response

import shared.services.locked_testcase_reads as locked_module
import shared.services.pinned_file as pinned_module
from arena.config import settings as arena_settings
from arena.models.arena_problems import ArenaProblem
from arena.routes import admin_problem_judgment_reference as arena_owner
from arena.services.problem_access_service import ActorPrivileges
from autojudge.config import settings as autojudge_settings
from shared import db_schema
from shared.enumerations import ArenaRole, ProblemValidatorType, RoleEnum
from web.config import settings as web_settings
from web.dependencies import ContestAdminContext
from web.routes import contest_admin_problem_judgment_reference as web_owner
from web.routes import contest_problem_access

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]

KINDS = ("web-owner", "arena-owner")
_ACTOR = SimpleNamespace(role=RoleEnum.UBERADMIN)
_CONTEST = SimpleNamespace(id="contest", login_slug="contest", active=True)
_ARENA_ADMIN = SimpleNamespace(id="admin", role=ArenaRole.ARENA_ADMIN, can_edit=True)
#: The seeded Arena problem's owner, without administrator rights.
_ARENA_OWNER = SimpleNamespace(id="owner", role=ArenaRole.ARENA_USER, can_edit=True)
_ARENA_USERS = {user.id: user for user in (_ARENA_ADMIN, _ARENA_OWNER)}


class _Tracked:
    """A file handle that records its closing and can fail its reads."""

    def __init__(self, handle: BinaryIO) -> None:
        self._handle = handle
        self.fail_reads = False

    def read(self, size: int = -1) -> bytes:
        if self.fail_reads:
            raise OSError("read failed")
        return self._handle.read(size)

    def fileno(self) -> int:
        return self._handle.fileno()

    def close(self) -> None:
        self._handle.close()

    @property
    def closed(self) -> bool:
        return self._handle.closed


@pytest.fixture(autouse=True)
async def _checker_problems(pg_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make both seeded problems output checkers, and point the routes at the files."""
    root = Path(autojudge_settings.PROBLEM_TESTCASE_DIR)
    monkeypatch.setattr(arena_settings, "PROBLEM_TESTCASE_DIR_ROOT", root)
    monkeypatch.setattr(web_settings, "PROBLEM_TESTCASE_DIR_ROOT", root)
    assert domain_case_root("arena") == arena_settings.PROBLEM_TESTCASE_DIR
    assert domain_case_root("contest") == web_settings.PROBLEM_TESTCASE_DIR
    async with pg_engine.begin() as connection:
        for problems, problem_id in ((db_schema.problems, PROBLEM), (db_schema.arena_problems, ARENA)):
            await connection.execute(
                update(problems)
                .where(problems.c.id == problem_id)
                .values(validator_type=ProblemValidatorType.OUTPUT_CHECKER)
            )

    for domain, problem_id in (("contest", PROBLEM), ("arena", ARENA)):
        directory = domain_case_root(domain) / problem_id
        for output in directory.glob("*.out"):
            output.rename(output.with_suffix(".ref"))

    async def _web_problem(*_args: object) -> SimpleNamespace:
        return SimpleNamespace(validator_type=ProblemValidatorType.OUTPUT_CHECKER)

    async def _arena_problem(_problem_id: str, _user: object, session: AsyncSession) -> ArenaProblem | None:
        return await session.get(ArenaProblem, ARENA)

    async def _privileges(_session: AsyncSession, user_id: str) -> ActorPrivileges:
        user = _ARENA_USERS[user_id]
        return ActorPrivileges(role=user.role, can_edit=user.can_edit)

    async def _contest_state(_session: AsyncSession, _contest: object) -> None:
        return None

    async def _contest_role(_session: AsyncSession, _contest: object, actor: Any) -> RoleEnum:
        return RoleEnum(actor.role)

    # The access checks have their own tests; these drive the handlers' locked reads.
    # The Arena lookups return real rows so the under-lock rechecks can refresh them;
    # users and contests are not in this schema, so their fresh reads are stubbed.
    monkeypatch.setattr(arena_owner, "current_actor_privileges", _privileges)
    monkeypatch.setattr(contest_problem_access, "refresh_contest_state", _contest_state)
    monkeypatch.setattr(contest_problem_access, "current_contest_role", _contest_role)
    monkeypatch.setattr(web_owner, "get_problem_in_contest", _web_problem)
    monkeypatch.setattr(arena_owner, "get_problem_or_403", _arena_problem)


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[_Tracked]:
    """Record every handle the locked read opens."""
    handles: list[_Tracked] = []
    original = pinned_module._open_handle

    def _open(path: Path) -> Any:
        tracked = _Tracked(original(path))
        handles.append(tracked)
        return tracked

    monkeypatch.setattr(pinned_module, "_open_handle", _open)
    return handles


def _domain(kind: str) -> tuple[Any, Any, str]:
    if kind.startswith("web"):
        return db_schema.problems, db_schema.test_cases, PROBLEM
    return db_schema.arena_problems, db_schema.arena_test_cases, ARENA


async def _download(kind: str, session: AsyncSession, *, tc: int = 1, arena_user: object = _ARENA_ADMIN) -> Response:
    """Call one real download handler as its route does."""
    if kind == "web-owner":
        admin = ContestAdminContext(contest=cast(Any, _CONTEST), session=session, actor=cast(Any, _ACTOR))
        return await web_owner.problem_judgment_reference_download(PROBLEM, f"{PROBLEM}-tc-{tc}", admin)
    return await arena_owner.admin_problem_judgment_reference_download(
        ARENA, f"{ARENA}-tc-{tc}", cast(Any, arena_user), session
    )


async def _drain(response: Response, *, disconnect: bool = False) -> bytes:
    """Run the response as an ASGI server would and return its body."""
    body = bytearray()

    async def receive() -> dict[str, Any]:
        if disconnect:
            return {"type": "http.disconnect"}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    spec = "2.0" if disconnect else "2.4"
    await response(cast(Any, {"type": "http", "asgi": {"spec_version": spec}}), receive, send)
    return bytes(body)


async def _hold_row(editor: AsyncConnection, kind: str) -> None:
    problems, _cases, problem_id = _domain(kind)
    await editor.execute(select(problems.c.id).where(problems.c.id == problem_id).with_for_update())


@pytest.mark.parametrize("kind", ("web-owner", "arena-owner"))
async def test_an_owner_download_by_id_follows_a_concurrent_reorder(
    pg_engine: AsyncEngine, kind: str, opened: list[_Tracked]
) -> None:
    _problems, cases, problem_id = _domain(kind)
    directory = domain_case_root("contest" if kind.startswith("web") else "arena") / problem_id
    async with pg_engine.connect() as editor, pg_engine.connect() as observer:
        transaction = await editor.begin()
        await _hold_row(editor, kind)
        # Swap cases 1 and 2: rows, then the files, as a promotion does before its commit.
        for case_id, ordinal in ((f"{problem_id}-tc-1", 99), (f"{problem_id}-tc-2", 1), (f"{problem_id}-tc-1", 2)):
            await editor.execute(update(cases).where(cases.c.id == case_id).values(ordinal=ordinal))
        async with AsyncSession(pg_engine) as session:
            pid = await backend_pid(session)
            download = asyncio.create_task(_download(kind, session, tc=1))
            await wait_until_blocked(observer, pid)
            (directory / "001.ref").rename(directory / "swap.ref")
            (directory / "002.ref").rename(directory / "001.ref")
            (directory / "swap.ref").rename(directory / "002.ref")
            await transaction.commit()
            response = await download
    assert await _drain(response) == b"OLD 1\n"
    assert all(handle.closed for handle in opened)


@pytest.mark.parametrize("kind", KINDS)
async def test_a_pinned_file_keeps_its_bytes_after_a_later_promotion(
    pg_engine: AsyncEngine, kind: str, opened: list[_Tracked]
) -> None:
    _problems, _cases, problem_id = _domain(kind)
    directory = domain_case_root("contest" if kind.startswith("web") else "arena") / problem_id
    async with AsyncSession(pg_engine) as session:
        response = await _download(kind, session)
    # A later action promotes a new directory by rename.
    shutil.move(directory, directory.with_name(f"{problem_id}.old"))
    directory.mkdir()
    (directory / "001.ref").write_bytes(b"NEWER\n")
    assert await _drain(response) == b"OLD 1\n"
    assert [handle.closed for handle in opened] == [True]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_lock_timeout_answers_503_and_restores_lock_timeout(
    pg_engine: AsyncEngine, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(locked_module, "DOWNLOAD_LOCK_TIMEOUT_MS", 100)
    async with pg_engine.connect() as editor, pg_engine.connect() as reader:
        transaction = await editor.begin()
        await _hold_row(editor, kind)
        await reader.execute(text("SET lock_timeout = '7s'"))
        await reader.commit()
        session = AsyncSession(bind=reader)
        with pytest.raises(HTTPException) as refused:
            await _download(kind, session)
        await session.close()
        assert await reader.scalar(text("SHOW lock_timeout")) == "7s"
        await transaction.rollback()
    assert refused.value.status_code == 503
    assert refused.value.headers == {"Retry-After": str(locked_module.RETRY_AFTER_SECONDS)}


@pytest.mark.parametrize("kind", KINDS)
async def test_an_unresolved_publication_answers_503(
    pg_engine: AsyncEngine, kind: str, monkeypatch: pytest.MonkeyPatch, opened: list[_Tracked]
) -> None:
    monkeypatch.setattr(locked_module, "unresolved_publication", lambda _root, _problem: Path("journal"))
    async with AsyncSession(pg_engine) as session:
        with pytest.raises(HTTPException) as refused:
            await _download(kind, session)
    assert refused.value.status_code == 503
    assert opened == []


@pytest.mark.parametrize("kind", KINDS)
async def test_the_handle_is_closed_on_error_and_on_disconnect(
    pg_engine: AsyncEngine, kind: str, opened: list[_Tracked]
) -> None:
    async with AsyncSession(pg_engine) as session:
        failing = await _download(kind, session)
    opened[-1].fail_reads = True
    # Under ASGI 2.4, Starlette reports a failed body read as a client disconnect.
    with pytest.raises((OSError, ClientDisconnect)):
        await _drain(failing)
    assert opened[-1].closed

    async with AsyncSession(pg_engine) as session:
        dropped = await _download(kind, session)
    # The client goes away before the first body chunk.
    await _drain(dropped, disconnect=True)
    assert opened[-1].closed


@pytest.mark.parametrize("kind", KINDS)
async def test_a_failure_between_pinning_and_handoff_closes_the_handle(
    pg_engine: AsyncEngine, kind: str, opened: list[_Tracked], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken(self: object, pinned: object) -> None:
        raise RuntimeError("response could not be built")

    monkeypatch.setattr(pinned_module.PinnedFileResponse, "__init__", _broken)
    async with AsyncSession(pg_engine) as session:
        with pytest.raises(RuntimeError, match="could not be built"):
            await _download(kind, session)
    assert [handle.closed for handle in opened] == [True]


async def _row_lock_free(observer: AsyncConnection, kind: str) -> bool:
    """Report whether another transaction could lock the problem row ``FOR UPDATE`` now."""
    problems, _cases, problem_id = _domain(kind)
    try:
        async with observer.begin():
            await observer.execute(
                select(problems.c.id).where(problems.c.id == problem_id).with_for_update(nowait=True)
            )
    except DBAPIError as exc:
        assert locked_module._is_lock_timeout(exc)
        return False
    return True


@pytest.mark.parametrize("kind", KINDS)
async def test_the_file_is_opened_under_the_lock_and_the_transaction_ends_at_return(
    pg_engine: AsyncEngine, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}
    original = locked_module.open_pinned_file
    async with pg_engine.connect() as observer, pg_engine.connect() as reader:
        await reader.execute(text("SET lock_timeout = '7s'"))
        await reader.commit()
        session = AsyncSession(bind=reader)

        async def _open_watched(path: Path, filename: str) -> Any:
            # Inside the successful request transaction, at the moment of opening.
            seen["lock_timeout"] = await session.scalar(text("SHOW lock_timeout"))
            seen["row_free"] = await _row_lock_free(observer, kind)
            return await original(path, filename)

        monkeypatch.setattr(locked_module, "open_pinned_file", _open_watched)
        response = await _download(kind, session)
        seen["in_transaction_at_return"] = session.in_transaction()
        seen["row_free_at_return"] = await _row_lock_free(observer, kind)
        await session.close()
    assert seen == {
        "lock_timeout": "7s",
        "row_free": False,
        "in_transaction_at_return": False,
        "row_free_at_return": True,
    }
    assert await _drain(response) == b"OLD 1\n"


#: What a concurrent transaction commits to take the Arena owner download's access away.
_ACCESS_LOSS = {"arena-owner": {"owner_id": "new-owner"}}


@pytest.mark.parametrize("lose_access", (False, True), ids=("control", "access-lost"))
@pytest.mark.parametrize("kind", tuple(_ACCESS_LOSS))
async def test_arena_access_lost_while_waiting_for_the_lock_answers_404(
    pg_engine: AsyncEngine, kind: str, lose_access: bool, opened: list[_Tracked]
) -> None:
    arena_problems = db_schema.arena_problems
    async with pg_engine.begin() as connection:
        await connection.execute(update(arena_problems).where(arena_problems.c.id == ARENA).values(enabled=True))
    async with pg_engine.connect() as editor, pg_engine.connect() as observer:
        transaction = await editor.begin()
        await _hold_row(editor, kind)
        if lose_access:
            await editor.execute(
                update(arena_problems).where(arena_problems.c.id == ARENA).values(**_ACCESS_LOSS[kind])
            )
        async with AsyncSession(pg_engine) as session:
            pid = await backend_pid(session)
            # The owner passes the access check before the editor commits the transfer.
            download = asyncio.create_task(_download(kind, session, arena_user=_ARENA_OWNER))
            await wait_until_blocked(observer, pid)
            await transaction.commit()
            if not lose_access:
                assert await _drain(await download) == b"OLD 1\n"
                return
            with pytest.raises(HTTPException) as refused:
                await download
    assert refused.value.status_code == 404
    assert opened == []
