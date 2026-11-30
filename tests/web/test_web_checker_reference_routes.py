#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest owner routes for one checker case's reference output (issue #13)."""

# ruff: noqa: F811 - `upcoming_contest` is a fixture imported from the shared editor harness.

from __future__ import annotations

import io
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi_flash import FlashDep
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from valkey.asyncio import Valkey

import shared.services.locked_testcase_reads as locked_module
from shared.contest_events import ContestEventKind
from shared.enumerations import ProblemValidatorType, RoleEnum
from shared.services.testcase_files import get_testcase_path, save_testcase_files, save_testcase_reference
from shared.tc_zip import build_single_testcase_zip
from tests.conftest import _make_user
from tests.web.test_contest_admin_problem_chooser import (  # reuse the editor harness
    _build_app,
    upcoming_contest,  # noqa: F401
)
from web.config import settings
from web.dependencies import ContestAdminContext, ContestContext, get_contest_context
from web.models import ContestEvent
from web.models.contest import Contest
from web.models.problem import Problem, ProblemTestCase
from web.models.users import UberAdmin, User
from web.routes import contest_judging_fix
from web.routes.contest_admin_problem_tc import router as satellite_tc_router
from web.routes.contest_admin_problem_tc_pages import router as tc_pages_router
from web.routes.contest_judging_fix import get_judging_data_context
from web.services import problem_case_actions

ROOT = settings.PROBLEM_TESTCASE_DIR
#: The editor harness's contest.
SLUG = "chooser-contest"


@pytest_asyncio.fixture
async def client(session: AsyncSession, upcoming_contest: Contest, uberadmin: UberAdmin) -> AsyncClient:  # noqa: F811
    app = _build_app(session, upcoming_contest, uberadmin)
    app.include_router(satellite_tc_router)
    app.include_router(tc_pages_router)

    @app.get("/flashes")
    async def _flashes(flash: FlashDep) -> list[str]:
        return [str(message) for message in flash.get_flashed_messages()]

    await session.commit()
    contest_id, actor_id = upcoming_contest.id, uberadmin.id

    async def _fresh_ctx() -> ContestAdminContext:
        # Production builds a context per request. The harness shares one session,
        # and a locked download ends its transaction, expiring loaded instances.
        contest = await session.get(Contest, contest_id, populate_existing=True)
        actor = await session.get(UberAdmin, actor_id, populate_existing=True)
        assert contest is not None and actor is not None
        return ContestAdminContext(contest=contest, session=session, actor=actor)

    async def _fresh_contest_ctx() -> ContestContext:
        ctx = await _fresh_ctx()
        return ContestContext(contest=ctx.contest, session=ctx.session, actor=ctx.actor)

    app.dependency_overrides[get_contest_context] = _fresh_contest_ctx
    app.dependency_overrides[get_judging_data_context] = _fresh_ctx
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False)


async def _problem(
    session: AsyncSession,
    contest: Contest,
    *,
    strategy: ProblemValidatorType = ProblemValidatorType.OUTPUT_CHECKER,
    references: tuple[bytes | None, ...] = (b"ref-1\n", None),
    ordinal: int = 1,
) -> tuple[str, list[str]]:
    problem = Problem(
        title="Reference Problem",
        validator_type=strategy,
        color="#000000",
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        contest_id=contest.id,
        ordinal=ordinal,
    )
    session.add(problem)
    await session.flush()
    problem_id = problem.id
    cases = []
    for index, reference in enumerate(references, start=1):
        checker = strategy is ProblemValidatorType.OUTPUT_CHECKER
        output = f"out-{index}\n".encode() if index == 1 or not checker else None
        reference_size = (
            save_testcase_reference(problem_id, index, reference, ROOT) if checker and reference is not None else None
        )
        in_size, out_size = save_testcase_files(problem_id, index, f"in-{index}\n".encode(), output, ROOT)
        case = ProblemTestCase(
            problem_id=problem_id,
            ordinal=index,
            is_sample=index == 1,
            explanation=f"Why case {index}.",
            input_size_bytes=in_size,
            output_size_bytes=out_size,
            reference_size_bytes=reference_size,
        )
        session.add(case)
        cases.append(case)
    await session.commit()
    # The harness shares this session with the app, and a locked download ends
    # its transaction, which expires every loaded instance: tests use plain ids.
    return problem_id, [case.id for case in cases]


def _url(slug: str, problem_id: str, tc_id: str, suffix: str = "") -> str:
    return f"/c/{SLUG}/admin/problems/{problem_id}/judgment/test-cases/{tc_id}/reference{suffix}"


def _file(problem_id: str, ordinal: int, ext: str) -> bytes | None:
    path = get_testcase_path(problem_id, ordinal, ext, ROOT)
    return path.read_bytes() if path.exists() else None


async def _flashes(client: AsyncClient) -> list[str]:
    response = await client.get("/flashes")
    return list(response.json())


async def _committed_state(session: AsyncSession, problem_id: str) -> tuple[object, ...]:
    """Read the committed rows a refused action must leave alone, bypassing the identity map."""
    await session.rollback()
    problem = (
        await session.execute(
            select(Problem.artifact_generation, Problem.public_export_generation)
            .where(Problem.id == problem_id)
            .execution_options(populate_existing=True)
        )
    ).one()
    cases = (
        await session.execute(
            select(
                ProblemTestCase.id,
                ProblemTestCase.ordinal,
                ProblemTestCase.is_sample,
                ProblemTestCase.input_size_bytes,
                ProblemTestCase.output_size_bytes,
                ProblemTestCase.reference_size_bytes,
                ProblemTestCase.explanation,
            )
            .where(ProblemTestCase.problem_id == problem_id)
            .order_by(ProblemTestCase.ordinal)
        )
    ).all()
    return tuple(problem), tuple(tuple(row) for row in cases)


async def _out_size(session: AsyncSession, tc_id: str) -> int | None:
    return await session.scalar(
        select(ProblemTestCase.reference_size_bytes)
        .where(ProblemTestCase.id == tc_id)
        .execution_options(populate_existing=True)
    )


@pytest.mark.asyncio
async def test_upload_replace_download_and_remove(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    problem_id, (case1, case2) = await _problem(session, upcoming_contest)
    input_before = _file(problem_id, 2, "in")
    async with client:
        assert (await client.get(_url(SLUG, problem_id, case2))).status_code == 404

        upload = await client.post(
            _url(SLUG, problem_id, case2),
            files={"reference_file": ("r.txt", "olá\r\n".encode())},
        )
        assert upload.status_code == 303
        assert upload.headers["location"].endswith(f"#tc-{case2}")
        assert _file(problem_id, 2, "ref") == "olá\n".encode()
        assert _file(problem_id, 2, "in") == input_before
        assert await _out_size(session, case2) == len("olá\n".encode())

        download = await client.get(_url(SLUG, problem_id, case2))
        assert download.status_code == 200
        assert download.content == "olá\n".encode()
        assert download.headers["content-type"] == "text/plain; charset=utf-8"
        assert download.headers["content-disposition"].startswith("attachment;")

        removed = await client.post(_url(SLUG, problem_id, case2, "/delete"))
        assert removed.status_code == 303
        assert _file(problem_id, 2, "ref") is None
        assert await _out_size(session, case2) is None
        assert _file(problem_id, 2, "in") == input_before
    assert _file(problem_id, 1, "ref") == b"ref-1\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [b"a\x00b", b"\xff\xfe"], ids=["nul", "malformed"])
async def test_a_binary_upload_is_refused_and_changes_nothing(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    bad: bytes,
) -> None:
    problem_id, (case1, _case2) = await _problem(session, upcoming_contest)
    before = await _committed_state(session, problem_id)
    async with client:
        response = await client.post(_url(SLUG, problem_id, case1), files={"reference_file": ("r.bin", bad)})
        flashes = await _flashes(client)
    assert response.status_code == 303
    expected = "contains a NUL byte" if b"\x00" in bad else "is not valid UTF-8 text"
    assert any(expected in message for message in flashes), flashes
    assert _file(problem_id, 1, "ref") == b"ref-1\n"
    assert await _committed_state(session, problem_id) == before


@pytest.mark.asyncio
async def test_post_start_without_confirmation_changes_nothing(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    problem_id, (case1, _case2) = await _problem(session, upcoming_contest)
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=5)
    await session.commit()
    async with client:
        upload = await client.post(_url(SLUG, problem_id, case1), files={"reference_file": ("r.txt", b"new\n")})
        removed = await client.post(_url(SLUG, problem_id, case1, "/delete"))
        # Download stays available to the contest's administrators.
        download = await client.get(_url(SLUG, problem_id, case1))
    assert (upload.status_code, removed.status_code) == (409, 409)
    assert _file(problem_id, 1, "ref") == b"ref-1\n"
    assert (download.status_code, download.content) == (200, b"ref-1\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["upload", "delete"])
async def test_the_contest_starting_while_waiting_for_the_lock_refuses(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """C3: the gate is decided again under the lock, from the row, not the request's copy."""
    problem_id, (case1, _case2) = await _problem(session, upcoming_contest)
    contest_id = upcoming_contest.id
    before = await _committed_state(session, problem_id)
    original_lock = contest_judging_fix.lock_problem_row

    async def _start_then_lock(lock_session: AsyncSession, domain: str, locked_id: str) -> bool:
        # The contest starts while the request waits; the request's Contest still says upcoming.
        await lock_session.execute(
            update(Contest)
            .where(Contest.id == contest_id)
            .values(start_time=datetime.now(UTC) - timedelta(minutes=1))
            .execution_options(synchronize_session=False)
        )
        return await original_lock(lock_session, domain, locked_id)

    monkeypatch.setattr(contest_judging_fix, "lock_problem_row", _start_then_lock)
    async with client:
        if action == "upload":
            response = await client.post(_url(SLUG, problem_id, case1), files={"reference_file": ("r.txt", b"new\n")})
        else:
            response = await client.post(_url(SLUG, problem_id, case1, "/delete"))
    assert response.status_code == 409
    assert _file(problem_id, 1, "ref") == b"ref-1\n"
    assert await _committed_state(session, problem_id) == before


@pytest.mark.asyncio
async def test_a_problem_of_another_contest_is_refused(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
) -> None:
    other = Contest(
        contest_name="Other Contest",
        contest_url="http://other.example.com",
        login_slug="other-contest",
        start_time=datetime.now(UTC) + timedelta(hours=2),
        duration_minutes=120,
        stop_answers_after=120,
        stop_updating_scoreboard=120,
        clarifications_timeout_minutes=10,
        created_by_uberadmin_id=uberadmin.id,
    )
    session.add(other)
    await session.flush()
    foreign_id, (case1, _case2) = await _problem(session, other)
    async with client:
        download = await client.get(_url(SLUG, foreign_id, case1))
        upload = await client.post(_url(SLUG, foreign_id, case1), files={"reference_file": ("r.txt", b"new\n")})
    assert download.status_code == 404
    assert upload.status_code == 303
    assert _file(foreign_id, 1, "ref") == b"ref-1\n"


@pytest.mark.asyncio
async def test_a_standard_problem_and_a_foreign_case_are_404(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    standard_id, (std_case, _x) = await _problem(session, upcoming_contest, strategy=ProblemValidatorType.STANDARD)
    checker_id, _cases = await _problem(session, upcoming_contest, ordinal=2)
    async with client:
        assert (await client.get(_url(SLUG, standard_id, std_case))).status_code == 404
        response = await client.post(_url(SLUG, standard_id, std_case), files={"reference_file": ("r", b"x")})
        assert response.status_code == 404
        assert (await client.post(_url(SLUG, standard_id, std_case, "/delete"))).status_code == 404
        assert (await client.get(_url(SLUG, checker_id, std_case))).status_code == 404
        assert (await client.post(_url(SLUG, checker_id, std_case, "/delete"))).status_code == 404
    assert _file(standard_id, 1, "out") == b"out-1\n"


@pytest.mark.asyncio
async def test_pages_show_the_three_reference_states(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    problem_id, (case1, case2, case3) = await _problem(session, upcoming_contest, references=(b"ref-1\n", None, b""))
    async with client:
        listing = await client.get(f"/c/{SLUG}/admin/problems/{problem_id}/judgment/test-cases")
        assert listing.status_code == 200
        for text in ("No reference output", "Empty (0 bytes)", "Download reference", "Remove reference"):
            assert text in listing.text
        assert _url(SLUG, problem_id, case1) in listing.text

        for case, expected in ((case1, "ref-1"), (case2, "No reference output."), (case3, "Empty (0 bytes).")):
            edit = await client.get(f"/c/{SLUG}/admin/problems/{problem_id}/test-cases/{case}/edit")
            assert edit.status_code == 200
            assert "Reference output" in edit.text
            assert expected in edit.text

        moved = await client.post(f"/c/{SLUG}/admin/problems/{problem_id}/test-cases/{case3}/move?new_ordinal=1")
        assert moved.status_code == 200
        assert "No reference output" in moved.text
        assert "Remove reference" in moved.text


@pytest.mark.asyncio
async def test_a_large_reference_does_not_prevent_inline_edit(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    big = b"9" * (20 * 1024)
    problem_id, (case1, _case2) = await _problem(session, upcoming_contest, references=(big, None))
    async with client:
        edit = await client.get(f"/c/{SLUG}/admin/problems/{problem_id}/test-cases/{case1}/edit")
        listing = await client.get(f"/c/{SLUG}/admin/problems/{problem_id}/judgment/test-cases")
    assert "too large to edit inline" not in edit.text
    assert "Reference output" in edit.text
    assert "Truncated: download for the full text." in edit.text
    assert "9" * 5000 not in edit.text  # bounded preview, not the whole file
    assert "offline only" not in listing.text


def _bulk_zip(output: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("in/0001.in", b"bulk-in\n")
        archive.writestr("reference/0001.ref", output)
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_every_zip_path_refuses_a_reference_with_nul(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    """F4: valid UTF-8 holding NUL is refused with a flash, never a 500, on every archive path."""
    problem_id, (case1, _case2) = await _problem(session, upcoming_contest)
    nul = b"ok\x00ok\n"
    single = build_single_testcase_zip(b"z-in\n", b"example", None, checker=True, reference_bytes=nul)
    before = {(ordinal, ext): _file(problem_id, ordinal, ext) for ordinal in (1, 2) for ext in ("in", "out", "ref")}
    committed = await _committed_state(session, problem_id)
    base = f"/c/{SLUG}/admin/problems/{problem_id}"
    posts = (
        (f"{base}/judgment/test-cases/upload", {"tc_add_zip": ("a.zip", single)}),
        (f"{base}/judgment/test-cases/bulk", {"tc_bulk_zip": ("b.zip", _bulk_zip(nul))}),
        (f"{base}/judgment/test-cases/{case1}/replace", {"zip_file": ("r.zip", single)}),
        (f"{base}/test-cases/{case1}/replace", {"zip_file": ("r.zip", single)}),
    )
    outcomes = []
    async with client:
        for url, files in posts:
            response = await client.post(url, files=files)
            outcomes.append((url, response.status_code, response.text[:300], await _flashes(client)))
            assert await _committed_state(session, problem_id) == committed, url
            assert {key: _file(problem_id, *key) for key in before} == before, url
    for url, status, _body, flashes in outcomes:
        # Every archive path redirects and flashes the refusal, as the plan specifies.
        assert status == 303, (url, status)
        assert any("contains a NUL byte" in message for message in flashes), (url, flashes)
    after = {(ordinal, ext): _file(problem_id, ordinal, ext) for ordinal in (1, 2) for ext in ("in", "out", "ref")}
    assert after == before
    assert _file(problem_id, 3, "in") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("deactivate", [False, True], ids=["control", "deactivated"])
async def test_the_owner_download_refuses_a_contest_deactivated_while_waiting(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    deactivate: bool,
) -> None:
    """C12: the administrators' download re-decides that the contest is still active under the lock."""
    problem_id, (case1, _case2) = await _problem(session, upcoming_contest)
    contest_id = upcoming_contest.id
    original_lock = locked_module._lock_checker_problem

    async def _deactivate_then_lock(lock_session: AsyncSession, table: object, locked_id: str) -> None:
        if deactivate:
            await lock_session.execute(
                update(Contest)
                .where(Contest.id == contest_id)
                .values(active=False)
                .execution_options(synchronize_session=False)
            )
        await original_lock(lock_session, table, locked_id)

    monkeypatch.setattr(locked_module, "_lock_checker_problem", _deactivate_then_lock)
    async with client:
        response = await client.get(_url(SLUG, problem_id, case1))
    assert response.status_code == (404 if deactivate else 200)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["upload", "delete", "download"])
@pytest.mark.parametrize("demote", [False, True], ids=["control", "demoted"])
async def test_a_contest_admin_demoted_while_waiting_is_refused(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    demote: bool,
) -> None:
    """C17: the actor's role in the contest is read again under the lock, not trusted from the request."""
    admin = _make_user(session, upcoming_contest, uberadmin, f"admin_{route}_{demote}", "Admin", RoleEnum.ADMIN)
    await session.flush()
    admin_id, contest_id = admin.id, upcoming_contest.id
    problem_id, (case1, _case2) = await _problem(session, upcoming_contest)
    before = await _committed_state(session, problem_id)

    async def _as_admin() -> ContestAdminContext:
        contest = await session.get(Contest, contest_id, populate_existing=True)
        actor = await session.get(User, admin_id, populate_existing=True)
        assert contest is not None and actor is not None
        return ContestAdminContext(contest=contest, session=session, actor=actor)

    async def _demote(lock_session: AsyncSession) -> None:
        if demote:  # a roster import makes the administrator a team while the request waits
            await lock_session.execute(
                update(User)
                .where(User.id == admin_id)
                .values(role=RoleEnum.TEAM)
                .execution_options(synchronize_session=False)
            )

    original_action_lock = contest_judging_fix.lock_problem_row
    original_read_lock = locked_module._lock_checker_problem

    async def _demote_then_lock_action(lock_session: AsyncSession, domain: str, locked_id: str) -> bool:
        await _demote(lock_session)
        return await original_action_lock(lock_session, domain, locked_id)

    async def _demote_then_lock_read(lock_session: AsyncSession, table: object, locked_id: str) -> None:
        await _demote(lock_session)
        await original_read_lock(lock_session, table, locked_id)

    monkeypatch.setattr(contest_judging_fix, "lock_problem_row", _demote_then_lock_action)
    monkeypatch.setattr(locked_module, "_lock_checker_problem", _demote_then_lock_read)
    client._transport.app.dependency_overrides[get_judging_data_context] = _as_admin  # type: ignore[attr-defined]
    async with client:
        if route == "download":
            response = await client.get(_url(SLUG, problem_id, case1))
        elif route == "upload":
            response = await client.post(_url(SLUG, problem_id, case1), files={"reference_file": ("r.txt", b"new\n")})
        else:
            response = await client.post(_url(SLUG, problem_id, case1, "/delete"))
    if route == "download":
        assert response.status_code == (403 if demote else 200)
        return
    assert response.status_code == (403 if demote else 303)
    if demote:
        assert _file(problem_id, 1, "ref") == b"ref-1\n"
        assert await _committed_state(session, problem_id) == before
    else:
        assert _file(problem_id, 1, "ref") == (b"new\n" if route == "upload" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["upload", "delete", "download"])
@pytest.mark.parametrize("disable", [False, True], ids=["control", "disabled"])
async def test_an_uberadmin_disabled_while_waiting_is_refused(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    disable: bool,
) -> None:
    """An UberAdmin disabled while the request waits loses the reference under the lock."""
    uberadmin_id = uberadmin.id
    problem_id, (case1, _case2) = await _problem(session, upcoming_contest)
    before = await _committed_state(session, problem_id)

    async def _disable(lock_session: AsyncSession) -> None:
        if disable:  # another UberAdmin disables the account while the request waits
            await lock_session.execute(
                update(UberAdmin)
                .where(UberAdmin.id == uberadmin_id)
                .values(is_enabled=False)
                .execution_options(synchronize_session=False)
            )

    original_action_lock = contest_judging_fix.lock_problem_row
    original_read_lock = locked_module._lock_checker_problem

    async def _disable_then_lock_action(lock_session: AsyncSession, domain: str, locked_id: str) -> bool:
        await _disable(lock_session)
        return await original_action_lock(lock_session, domain, locked_id)

    async def _disable_then_lock_read(lock_session: AsyncSession, table: object, locked_id: str) -> None:
        await _disable(lock_session)
        await original_read_lock(lock_session, table, locked_id)

    monkeypatch.setattr(contest_judging_fix, "lock_problem_row", _disable_then_lock_action)
    monkeypatch.setattr(locked_module, "_lock_checker_problem", _disable_then_lock_read)
    async with client:
        if route == "download":
            response = await client.get(_url(SLUG, problem_id, case1))
        elif route == "upload":
            response = await client.post(_url(SLUG, problem_id, case1), files={"reference_file": ("r.txt", b"new\n")})
        else:
            response = await client.post(_url(SLUG, problem_id, case1, "/delete"))
    if route == "download":
        assert response.status_code == (404 if disable else 200)
        return
    assert response.status_code == (404 if disable else 303)
    if disable:
        assert _file(problem_id, 1, "ref") == b"ref-1\n"
        assert await _committed_state(session, problem_id) == before
    else:
        assert _file(problem_id, 1, "ref") == (b"new\n" if route == "upload" else None)


@pytest.mark.asyncio
async def test_the_success_flash_names_the_cases_current_ordinal(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C15/C19: a reorder committed while the request waited moves the case; the flash follows it."""
    problem_id, (case1, case2) = await _problem(session, upcoming_contest, references=(b"ref-1\n", b"ref-2\n"))
    original_lock = problem_case_actions.lock_problem_row

    async def _reorder_then_lock(lock_session: AsyncSession, domain: str, locked_id: str) -> bool:
        for case_id, ordinal in ((case1, 99), (case2, 1), (case1, 2)):
            await lock_session.execute(
                update(ProblemTestCase)
                .where(ProblemTestCase.id == case_id)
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

    monkeypatch.setattr(problem_case_actions, "lock_problem_row", _reorder_then_lock)
    async with client:
        response = await client.post(_url(SLUG, problem_id, case1), files={"reference_file": ("r.txt", b"moved\n")})
        flashes = await _flashes(client)
    assert response.status_code == 303
    assert "Reference output of test case #2 saved." in flashes
    assert _file(problem_id, 2, "ref") == b"moved\n"
    assert _file(problem_id, 1, "ref") == b"ref-2\n"


@pytest.mark.asyncio
async def test_the_individual_editor_replaces_and_downloads_sample_output(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    """The sample and reference downloads expose their own current bytes."""
    problem_id, (sample, secret) = await _problem(
        session, upcoming_contest, references=(b"sample private\n", b"secret private\n")
    )
    base = f"/c/{SLUG}/admin/problems/{problem_id}"
    async with client:
        response = await client.post(
            f"{base}/test-cases/{sample}/replace",
            files={"sample_output_file": ("example.out", b"public\r\n")},
        )
        assert response.status_code == 303
        output = await client.get(f"{base}/test-cases/{sample}/download?file=output")
        assert output.status_code == 200 and output.content == b"public\n"
        reference = await client.get(_url(SLUG, problem_id, sample))
        assert reference.status_code == 200 and reference.content == b"sample private\n"
        missing = await client.get(f"{base}/test-cases/{secret}/download?file=output")
        assert missing.status_code == 404

    assert _file(problem_id, 1, "in") == b"in-1\n"
    assert _file(problem_id, 1, "ref") == b"sample private\n"


@pytest.mark.asyncio
async def test_zip_upload_as_sample_requires_sample_output(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    """The add-as-samples action enforces the final case state before it commits."""
    problem_id, _ = await _problem(session, upcoming_contest)
    url = f"/c/{SLUG}/admin/problems/{problem_id}/judgment/test-cases/upload"
    files = [
        build_single_testcase_zip(b"new", None, None, checker=True, reference_bytes=b"private"),
        build_single_testcase_zip(b"new", b"", None, checker=True, reference_bytes=b"private"),
    ]
    async with client:
        refused = await client.post(
            url, data={"tc_upload_samples": "true"}, files={"tc_add_zip": ("bad.zip", files[0])}
        )
        assert refused.status_code == 303
        assert _file(problem_id, 3, "in") is None
        added = await client.post(url, data={"tc_upload_samples": "true"}, files={"tc_add_zip": ("ok.zip", files[1])})
        assert added.status_code == 303
    assert _file(problem_id, 3, "in") == b"new"
    assert _file(problem_id, 3, "out") == b""
    assert _file(problem_id, 3, "ref") == b"private"


async def test_sample_output_with_nul_is_rejected_and_secret_edit_ignores_oversized_output(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    """Validate what will be published and drop unused secret output before sizing."""
    problem_id, (sample, secret) = await _problem(session, upcoming_contest)
    base = f"/c/{SLUG}/admin/problems/{problem_id}/test-cases"
    before = _file(problem_id, 1, "out")
    async with client:
        response = await client.post(
            f"{base}/{sample}/replace", files={"sample_output_file": ("example.out", b"sample\x00")}
        )
        assert response.status_code == 303
        assert any("contains a NUL byte" in message for message in await _flashes(client))
        assert _file(problem_id, 1, "out") == before
        response = await client.post(f"{base}/{secret}/edit", data={"tc_in": "changed\n", "tc_out": "x" * (11 * 1024)})
        assert response.status_code == 303

    assert _file(problem_id, 2, "in") == b"changed\n"
    assert _file(problem_id, 2, "out") is None


async def test_confirmed_reference_changes_after_start(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest, valkey_client: Valkey
) -> None:
    """Upload and deletion each confirm and publish one fix after the start."""
    problem_id, (case, _) = await _problem(session, upcoming_contest, references=(None, None))
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=10)
    await session.commit()
    client._transport.app.state.valkey_runtime = valkey_client  # type: ignore[attr-defined]
    confirmation = {
        "fix_problem": problem_id,
        "fix_generation": "0",
        "fix_count": "0",
        "fix_ack": "yes",
        "fix_category": "test_cases",
        "fix_reason": "Correct the private checker reference.",
        "fix_password": "TestPass1!",
    }
    url = _url(SLUG, problem_id, case)
    added = await client.post(url, data=confirmation, files={"reference_file": ("reference.txt", b"extra data\n")})
    assert added.status_code == 303
    download = await client.get(url)
    assert download.content == b"extra data\n"
    confirmation["fix_generation"] = "1"
    removed = await client.post(f"{url}/delete", data=confirmation)
    assert removed.status_code == 303
    assert (await client.get(url)).status_code == 404
    starts = (
        await session.scalars(
            select(ContestEvent.id).where(
                ContestEvent.problem_id == problem_id, ContestEvent.kind == ContestEventKind.JUDGING_FIX_STARTED
            )
        )
    ).all()
    assert len(starts) == 2
