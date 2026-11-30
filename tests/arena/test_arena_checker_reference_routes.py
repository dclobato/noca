#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena owner routes for one checker case's reference output (issue #13)."""

from __future__ import annotations

import io
import zipfile

import pytest
from fastapi_flash import FlashDep
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

import shared.services.locked_testcase_reads as locked_module
from arena.config import settings as arena_settings
from arena.models.arena_problems import ArenaProblem, ArenaTestCase
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_case_actions, admin_problem_service, admin_problem_tc_service
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.services.testcase_files import get_testcase_path
from shared.tc_zip import build_single_testcase_zip
from tests.arena._admin_problem_app import build_admin_app, create_user, login_token

ROOT = arena_settings.PROBLEM_TESTCASE_DIR


async def _client(session: AsyncSession, user_id: str | None) -> AsyncClient:
    app = build_admin_app(session)

    @app.get("/flashes")
    async def _flashes(flash: FlashDep) -> list[str]:
        return [str(message) for message in flash.get_flashed_messages()]

    cookies = {}
    if user_id is not None:
        user = await session.get(ArenaUser, user_id)
        assert user is not None
        cookies = {"arena_access_token": login_token(app, user)}
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", cookies=cookies, follow_redirects=False
    )


async def _problem(
    session: AsyncSession,
    owner_id: str,
    *,
    strategy: ProblemValidatorType = ProblemValidatorType.OUTPUT_CHECKER,
    references: tuple[bytes | None, ...] = (b"ref-1\n", None),
) -> tuple[str, list[str]]:
    problem = await admin_problem_service.create_problem(
        session,
        caller_id=owner_id,
        title="Reference Problem",
        source=None,
        hide_author_show_source=False,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="stmt",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        category_ids=[],
        validator_type=strategy,
    )
    writers = []
    for ordinal in range(1, len(references) + 1):
        _case, write_files = await admin_problem_tc_service.create_testcase(
            session,
            problem,
            input_content=f"in-{ordinal}\n",
            output_content=f"out-{ordinal}\n",
            is_sample=ordinal == 1,
            explanation=f"Why case {ordinal}.",
            testcase_dir=ROOT,
        )
        writers.append(write_files)
    await session.commit()
    for write_files in writers:
        write_files()
    if strategy is ProblemValidatorType.OUTPUT_CHECKER:
        for ordinal, reference in enumerate(references, start=1):
            path = get_testcase_path(problem.id, ordinal, "ref", ROOT)
            if reference is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(reference)
            await session.execute(
                ArenaTestCase.__table__.update()
                .where(ArenaTestCase.problem_id == problem.id, ArenaTestCase.ordinal == ordinal)
                .values(reference_size_bytes=None if reference is None else len(reference))
            )
        await session.commit()
    ids = list(
        (
            await session.scalars(
                select(ArenaTestCase.id).where(ArenaTestCase.problem_id == problem.id).order_by(ArenaTestCase.ordinal)
            )
        ).all()
    )
    return problem.id, ids


def _url(problem_id: str, tc_id: str, suffix: str = "") -> str:
    return f"/admin/problems/{problem_id}/judgment/test-cases/{tc_id}/reference{suffix}"


def _file(problem_id: str, ordinal: int, ext: str) -> bytes | None:
    path = get_testcase_path(problem_id, ordinal, ext, ROOT)
    return path.read_bytes() if path.exists() else None


async def _row(session: AsyncSession, tc_id: str) -> ArenaTestCase:
    row = await session.scalar(
        select(ArenaTestCase).where(ArenaTestCase.id == tc_id).execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _generation(session: AsyncSession, problem_id: str) -> int:
    value = await session.scalar(
        select(ArenaProblem.artifact_generation)
        .where(ArenaProblem.id == problem_id)
        .execution_options(populate_existing=True)
    )
    return int(value)


async def _flashes(client: AsyncClient) -> list[str]:
    return list((await client.get("/flashes")).json())


async def _committed_state(session: AsyncSession, problem_id: str) -> tuple[object, ...]:
    """Read the committed rows a refused action must leave alone, bypassing the identity map."""
    await session.rollback()
    problem = (
        await session.execute(
            select(
                ArenaProblem.artifact_generation,
                ArenaProblem.public_export_generation,
                ArenaProblem.owner_id,
                ArenaProblem.validator_type,
            )
            .where(ArenaProblem.id == problem_id)
            .execution_options(populate_existing=True)
        )
    ).one()
    cases = (
        await session.execute(
            select(
                ArenaTestCase.id,
                ArenaTestCase.ordinal,
                ArenaTestCase.is_sample,
                ArenaTestCase.input_size_bytes,
                ArenaTestCase.output_size_bytes,
                ArenaTestCase.reference_size_bytes,
                ArenaTestCase.explanation,
            )
            .where(ArenaTestCase.problem_id == problem_id)
            .order_by(ArenaTestCase.ordinal)
        )
    ).all()
    return tuple(problem), tuple(tuple(row) for row in cases)


# ---------------------------------------------------------------------------
# Authorization matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_authorization_matrix(session: AsyncSession) -> None:
    owner = await create_user(session, email="ref-owner@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    other = await create_user(session, email="ref-other@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    admin = await create_user(session, email="ref-admin@test.example", role=ArenaRole.ARENA_ADMIN)
    problem_id, (tc1, _tc2) = await _problem(session, owner.id)

    anonymous = await _client(session, None)
    async with anonymous:
        response = await anonymous.get(_url(problem_id, tc1))
        assert response.status_code in {302, 303, 401, 403}
        response = await anonymous.post(_url(problem_id, tc1, "/delete"))
        assert response.status_code in {302, 303, 401, 403}
    assert _file(problem_id, 1, "ref") == b"ref-1\n"

    intruder = await _client(session, other.id)
    async with intruder:
        assert (await intruder.get(_url(problem_id, tc1))).status_code == 404
        assert (await intruder.post(_url(problem_id, tc1, "/delete"))).status_code == 404
        upload = await intruder.post(_url(problem_id, tc1), files={"reference_file": ("r.txt", b"x\n")})
        assert upload.status_code == 404
    assert _file(problem_id, 1, "ref") == b"ref-1\n"

    for user_id in (owner.id, admin.id):
        client = await _client(session, user_id)
        async with client:
            download = await client.get(_url(problem_id, tc1))
            assert download.status_code == 200
            assert download.content == b"ref-1\n"
            # A case id of no case of this problem.
            assert (await client.get(_url(problem_id, "no-such-case"))).status_code == 404
            assert (await client.post(_url(problem_id, "no-such-case", "/delete"))).status_code == 404


@pytest.mark.asyncio
async def test_every_route_is_404_for_a_problem_that_is_not_a_checker(session: AsyncSession) -> None:
    owner = await create_user(session, email="ref-std@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    problem_id, (tc1, _tc2) = await _problem(session, owner.id, strategy=ProblemValidatorType.STANDARD)
    client = await _client(session, owner.id)
    async with client:
        assert (await client.get(_url(problem_id, tc1))).status_code == 404
        assert (await client.post(_url(problem_id, tc1), files={"reference_file": ("r", b"x")})).status_code == 404
        assert (await client.post(_url(problem_id, tc1, "/delete"))).status_code == 404
    assert _file(problem_id, 1, "out") == b"out-1\n"


@pytest.mark.asyncio
async def test_a_case_of_another_problem_is_404(session: AsyncSession) -> None:
    owner = await create_user(session, email="ref-cross@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    first, _ = await _problem(session, owner.id)
    _second, (foreign, _x) = await _problem(session, owner.id)
    client = await _client(session, owner.id)
    async with client:
        assert (await client.get(_url(first, foreign))).status_code == 404
        response = await client.post(_url(first, foreign), files={"reference_file": ("r", b"x")})
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_replace_and_remove(session: AsyncSession) -> None:
    owner = await create_user(session, email="ref-cycle@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    problem_id, (tc1, tc2) = await _problem(session, owner.id)
    input_before = _file(problem_id, 2, "in")
    generation = await _generation(session, problem_id)
    client = await _client(session, owner.id)

    async with client:
        absent = await client.get(_url(problem_id, tc2))
        assert absent.status_code == 404

        upload = await client.post(_url(problem_id, tc2), files={"reference_file": ("r.txt", "olá\r\n".encode())})
        assert upload.status_code == 303
        assert upload.headers["location"].endswith(f"#tc-{tc2}")
        assert _file(problem_id, 2, "ref") == "olá\n".encode()
        assert _file(problem_id, 2, "in") == input_before
        assert (await _row(session, tc2)).reference_size_bytes == len("olá\n".encode())
        assert await _generation(session, problem_id) == generation + 1

        download = await client.get(_url(problem_id, tc2))
        assert download.status_code == 200
        assert download.content == "olá\n".encode()
        assert download.headers["content-type"] == "text/plain; charset=utf-8"
        assert download.headers["content-disposition"].startswith("attachment;")

        empty = await client.post(_url(problem_id, tc2), files={"reference_file": ("r.txt", b"")})
        assert empty.status_code == 303
        assert _file(problem_id, 2, "ref") == b""
        assert (await _row(session, tc2)).reference_size_bytes == 0
        empty_download = await client.get(_url(problem_id, tc2))
        assert (empty_download.status_code, empty_download.content) == (200, b"")

        removed = await client.post(_url(problem_id, tc2, "/delete"), data={"return_to": "edit"})
        assert removed.status_code == 303
        assert removed.headers["location"].endswith(f"/testcases/{tc2}/edit")
        assert _file(problem_id, 2, "ref") is None
        assert _file(problem_id, 2, "in") == input_before
        row = await _row(session, tc2)
        assert row.reference_size_bytes is None
        assert row.is_sample is False
        assert row.explanation == "Why case 2."

    # The other case kept its sample flag and reference.
    assert (await _row(session, tc1)).is_sample is True
    assert _file(problem_id, 1, "ref") == b"ref-1\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [b"a\x00b", b"\xff\xfe"], ids=["nul", "malformed"])
async def test_a_binary_upload_is_refused_and_changes_nothing(session: AsyncSession, bad: bytes) -> None:
    owner = await create_user(
        session, email=f"ref-bad-{len(bad)}@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    owner_id = owner.id
    problem_id, (tc1, _tc2) = await _problem(session, owner_id)
    before = await _committed_state(session, problem_id)
    client = await _client(session, owner_id)
    async with client:
        response = await client.post(_url(problem_id, tc1), files={"reference_file": ("r.bin", bad)})
        flashes = await _flashes(client)
    assert response.status_code == 303
    expected = "contains a NUL byte" if b"\x00" in bad else "is not valid UTF-8 text"
    assert any(expected in message for message in flashes), flashes
    assert _file(problem_id, 1, "ref") == b"ref-1\n"
    assert await _committed_state(session, problem_id) == before


@pytest.mark.asyncio
async def test_pages_show_the_three_reference_states(session: AsyncSession) -> None:
    owner = await create_user(session, email="ref-pages@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    problem_id, (tc1, tc2, tc3) = await _problem(session, owner.id, references=(b"ref-1\n", None, b""))
    client = await _client(session, owner.id)
    async with client:
        listing = await client.get(f"/admin/problems/{problem_id}/judgment/test-cases")
        assert listing.status_code == 200
        assert "No reference output" in listing.text
        assert "Empty (0 bytes)" in listing.text
        assert "Download reference" in listing.text
        assert "Upload reference" in listing.text
        assert "Remove reference" in listing.text
        assert _url(problem_id, tc1) in listing.text

        for tc_id, expected in ((tc1, "ref-1"), (tc2, "No reference output."), (tc3, "Empty (0 bytes).")):
            edit = await client.get(f"/admin/problems/{problem_id}/testcases/{tc_id}/edit")
            assert edit.status_code == 200
            assert "Reference output" in edit.text
            assert expected in edit.text

        # The reorder fragment keeps the reference cells and actions.
        moved = await client.post(f"/admin/problems/{problem_id}/testcases/{tc3}/move?new_ordinal=1")
        assert moved.status_code == 200
        assert "No reference output" in moved.text
        assert "Remove reference" in moved.text


def _bulk_zip(output: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("in/0001.in", b"bulk-in\n")
        archive.writestr("reference/0001.ref", output)
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_every_zip_path_refuses_a_reference_with_nul(session: AsyncSession) -> None:
    """F4: valid UTF-8 holding NUL is refused with a flash, never a 500, on every archive path."""
    owner = await create_user(session, email="ref-zip-nul@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    owner_id = owner.id
    problem_id, (tc1, _tc2) = await _problem(session, owner_id)
    nul = b"ok\x00ok\n"
    single = build_single_testcase_zip(b"z-in\n", b"example", None, checker=True, reference_bytes=nul)
    before = {(ordinal, ext): _file(problem_id, ordinal, ext) for ordinal in (1, 2) for ext in ("in", "out", "ref")}
    committed = await _committed_state(session, problem_id)
    base = f"/admin/problems/{problem_id}"
    posts = (
        (f"{base}/judgment/test-cases/upload", {"tc_add_zip": ("a.zip", single)}),
        (f"{base}/judgment/test-cases/bulk", {"tc_bulk_zip": ("b.zip", _bulk_zip(nul))}),
        (f"{base}/judgment/test-cases/{tc1}/replace", {"zip_file": ("r.zip", single)}),
        (f"{base}/testcases/{tc1}/replace", {"zip_file": ("r.zip", single)}),
    )
    client = await _client(session, owner_id)
    async with client:
        for url, files in posts:
            response = await client.post(url, files=files)
            flashes = await _flashes(client)
            assert response.status_code == 303, url
            assert any("contains a NUL byte" in message for message in flashes), (url, flashes)
            assert await _committed_state(session, problem_id) == committed, url
            assert {key: _file(problem_id, *key) for key in before} == before, url
    after = {(ordinal, ext): _file(problem_id, ordinal, ext) for ordinal in (1, 2) for ext in ("in", "out", "ref")}
    assert after == before
    assert _file(problem_id, 3, "in") is None


#: What a concurrent transaction commits to take a reference change's right away.
_LOST = {
    "ownership": ({"owner_id": "__new_owner__"}, "You no longer own this problem."),
    "strategy": ({"validator_type": ProblemValidatorType.STANDARD}, "This problem no longer uses an output checker."),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["upload", "delete"])
@pytest.mark.parametrize("lost", tuple(_LOST))
async def test_access_lost_while_waiting_for_the_lock_refuses(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, lost: str, action: str
) -> None:
    """C2: ownership and strategy are decided again under the lock, from the row."""
    owner = await create_user(
        session, email=f"ref-lost-{lost}-{action}@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    heir = await create_user(
        session, email=f"ref-heir-{lost}-{action}@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    owner_id, heir_id = owner.id, heir.id
    problem_id, (tc1, _tc2) = await _problem(session, owner_id)
    before = await _committed_state(session, problem_id)
    change, message = _LOST[lost]
    values = {key: heir_id if value == "__new_owner__" else value for key, value in change.items()}
    original_lock = admin_problem_case_actions.lock_problem_row

    async def _change_then_lock(lock_session: AsyncSession, domain: str, locked_id: str) -> bool:
        # Committed by someone else while this request waited; its loaded problem is stale.
        await lock_session.execute(
            update(ArenaProblem)
            .where(ArenaProblem.id == locked_id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return await original_lock(lock_session, domain, locked_id)

    monkeypatch.setattr(admin_problem_case_actions, "lock_problem_row", _change_then_lock)
    client = await _client(session, owner_id)
    async with client:
        if action == "upload":
            response = await client.post(_url(problem_id, tc1), files={"reference_file": ("r.txt", b"new\n")})
        else:
            response = await client.post(_url(problem_id, tc1, "/delete"))
        flashes = await _flashes(client)
    assert response.status_code == 303
    assert message in flashes
    assert _file(problem_id, 1, "ref") == b"ref-1\n"
    assert await _committed_state(session, problem_id) == before


@pytest.mark.asyncio
async def test_an_administrator_keeps_the_override_after_a_transfer(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await create_user(session, email="ref-xfer-owner@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    heir = await create_user(session, email="ref-xfer-heir@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    admin = await create_user(session, email="ref-xfer-admin@test.example", role=ArenaRole.ARENA_ADMIN)
    problem_id, (tc1, _tc2) = await _problem(session, owner.id)
    original_lock = admin_problem_case_actions.lock_problem_row

    async def _transfer_then_lock(lock_session: AsyncSession, domain: str, locked_id: str) -> bool:
        await lock_session.execute(
            update(ArenaProblem)
            .where(ArenaProblem.id == locked_id)
            .values(owner_id=heir.id)
            .execution_options(synchronize_session=False)
        )
        return await original_lock(lock_session, domain, locked_id)

    monkeypatch.setattr(admin_problem_case_actions, "lock_problem_row", _transfer_then_lock)
    client = await _client(session, admin.id)
    async with client:
        response = await client.post(_url(problem_id, tc1), files={"reference_file": ("r.txt", b"new\n")})
    assert response.status_code == 303
    assert _file(problem_id, 1, "ref") == b"new\n"


#: Privilege changes an administrator commits while a reference request waits, and the refusal each gets.
_DEMOTIONS = {
    # An editor-owner loses ``can_edit``.
    "edit-revoked": (ArenaRole.ARENA_JUDGE, True, {"can_edit": False}, "You can no longer edit problems."),
    # An administrator, not the owner, keeps ``can_edit`` but loses the role: no override any more.
    "admin-demoted": (ArenaRole.ARENA_ADMIN, False, {"role": ArenaRole.ARENA_JUDGE, "can_edit": True}, None),
    # An editor-owner's account is deactivated (C18): ``can_edit`` and ownership survive, the account does not.
    "deactivated": (ArenaRole.ARENA_JUDGE, True, {"ativo": False}, "You can no longer edit problems."),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["upload", "delete", "download"])
@pytest.mark.parametrize("demotion", tuple(_DEMOTIONS))
async def test_privileges_revoked_while_waiting_for_the_lock_refuse(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, demotion: str, route: str
) -> None:
    """C11/C18: the caller's account, role and ``can_edit`` are read again under the lock."""
    role, owns, change, message = _DEMOTIONS[demotion]
    owner = await create_user(
        session, email=f"ref-dem-owner-{demotion}-{route}@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    caller = owner
    if not owns:
        caller = await create_user(session, email=f"ref-dem-caller-{demotion}-{route}@test.example", role=role)
    owner_id, caller_id = owner.id, caller.id
    problem_id, (tc1, _tc2) = await _problem(session, owner_id)
    before = await _committed_state(session, problem_id)

    async def _demote(lock_session: AsyncSession) -> None:
        await lock_session.execute(
            update(ArenaUser)
            .where(ArenaUser.id == caller_id)
            .values(**change)
            .execution_options(synchronize_session=False)
        )

    original_action_lock = admin_problem_case_actions.lock_problem_row
    original_read_lock = locked_module._lock_checker_problem

    async def _demote_then_lock_action(lock_session: AsyncSession, domain: str, locked_id: str) -> bool:
        await _demote(lock_session)
        return await original_action_lock(lock_session, domain, locked_id)

    async def _demote_then_lock_read(lock_session: AsyncSession, table: object, locked_id: str) -> None:
        await _demote(lock_session)
        await original_read_lock(lock_session, table, locked_id)

    monkeypatch.setattr(admin_problem_case_actions, "lock_problem_row", _demote_then_lock_action)
    monkeypatch.setattr(locked_module, "_lock_checker_problem", _demote_then_lock_read)
    client = await _client(session, caller_id)
    async with client:
        if route == "download":
            response = await client.get(_url(problem_id, tc1))
            flashes: list[str] = []
        elif route == "upload":
            response = await client.post(_url(problem_id, tc1), files={"reference_file": ("r.txt", b"new\n")})
            flashes = await _flashes(client)
        else:
            response = await client.post(_url(problem_id, tc1, "/delete"))
            flashes = await _flashes(client)
    if route == "download":
        assert response.status_code == 404
    else:
        assert response.status_code == 303
        assert (message or "You no longer own this problem.") in flashes
    assert _file(problem_id, 1, "ref") == b"ref-1\n"
    assert await _committed_state(session, problem_id) == before


@pytest.mark.asyncio
async def test_the_success_flash_names_the_cases_current_ordinal(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C15: a reorder committed while the request waited moves the case; the flash follows it."""
    owner = await create_user(session, email="ref-moved@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    owner_id = owner.id
    problem_id, (tc1, tc2) = await _problem(session, owner_id, references=(b"ref-1\n", b"ref-2\n"))
    original_lock = admin_problem_case_actions.lock_problem_row

    async def _reorder_then_lock(lock_session: AsyncSession, domain: str, locked_id: str) -> bool:
        for case_id, ordinal in ((tc1, 99), (tc2, 1), (tc1, 2)):
            await lock_session.execute(
                update(ArenaTestCase)
                .where(ArenaTestCase.id == case_id)
                .values(ordinal=ordinal)
                .execution_options(synchronize_session=False)
            )
        for ext in ("in", "out", "ref"):
            first, second = (get_testcase_path(problem_id, n, ext, ROOT) for n in (1, 2))
            swap = first.with_name(f"swap.{ext}")
            if first.exists():
                first.rename(swap)
            if second.exists():
                second.rename(first)
            if swap.exists():
                swap.rename(second)
        return await original_lock(lock_session, domain, locked_id)

    monkeypatch.setattr(admin_problem_case_actions, "lock_problem_row", _reorder_then_lock)
    client = await _client(session, owner_id)
    async with client:
        response = await client.post(_url(problem_id, tc1), files={"reference_file": ("r.txt", b"moved\n")})
        flashes = await _flashes(client)
    assert response.status_code == 303
    assert "Reference output of test case #2 saved." in flashes
    assert _file(problem_id, 2, "ref") == b"moved\n"
    assert _file(problem_id, 1, "ref") == b"ref-2\n"


@pytest.mark.asyncio
async def test_make_sample_and_demote_preserve_the_private_reference(session: AsyncSession) -> None:
    """Require an output on promotion and remove only that file on demotion."""
    owner = await create_user(
        session, email="checker-sample-edit@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    problem_id, (_, secret) = await _problem(session, owner.id, references=(None, b"private"))
    client = await _client(session, owner.id)
    base = f"/admin/problems/{problem_id}"
    toggle = f"{base}/judgment/test-cases/{secret}/toggle-sample"

    async with client:
        assert (await client.post(toggle)).status_code == 303
        assert (await _row(session, secret)).is_sample is False
        response = await client.post(
            f"{base}/testcases/{secret}/replace",
            data={"make_sample": "true"},
            files={"sample_output_file": ("example.out", b"")},
        )
        assert response.status_code == 303
        assert (await _row(session, secret)).is_sample is True
        public = await client.get(f"{base}/testcases/{secret}/download?file=output")
        assert public.status_code == 200 and public.content == b""
        assert (await client.post(toggle)).status_code == 303

    row = await _row(session, secret)
    assert row.is_sample is False and row.output_size_bytes is None
    assert _file(problem_id, 2, "out") is None
    assert _file(problem_id, 2, "ref") == b"private"


async def test_checker_edit_returns_sample_and_explanation_errors_together(session: AsyncSession) -> None:
    """A missing sample file field and invalid Markdown are both actionable."""
    owner = await create_user(session, email="sample-errors@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    problem_id, (sample, _) = await _problem(session, owner.id)
    client = await _client(session, owner.id)
    async with client:
        response = await client.post(
            f"/admin/problems/{problem_id}/testcases/{sample}/edit",
            data={"input_content": "1\n", "is_sample": "true", "explanation": "[external](https://example.com)"},
        )

    assert response.status_code == 422
    assert "A sample test case requires output." in response.text
    assert "Test-case explanation contains disallowed content: link." in response.text
