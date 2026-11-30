#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Test-case changes on interactive and output-checker Arena problems (#14).

A change -- adding, removing, reordering or replacing an input, and for a checker
adding, replacing or removing a reference output, by ZIP or through the
reference routes of issue #13 -- leaves completed judgments,
the active validator and the queue alone, and keeps a still-judgeable problem
enabled. Existing verdicts are refreshed only by the explicit, password-confirmed
"Rejudge all", which the judgment pages offer whenever the problem has
submissions. Every action first proves its own effect, so a refused edit cannot
pass for a harmless one.
"""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings as arena_settings
from arena.models.arena_problems import ArenaProblemCustomValidator
from shared.db_schema import security_events
from shared.db_schema.arena import arena_problem_custom_validators, arena_problems
from shared.db_schema.arena.arena_submissions import arena_submission_judgments, arena_submissions
from shared.enumerations import ArenaRole, CustomValidatorActiveState, ProblemValidatorType
from tests.arena._admin_problem_app import build_admin_app, create_user, login_token
from tests.arena.test_admin_problem_judgment import _cases, _make_problem, _on_disk, _page
from tests.arena.test_admin_submissions_route import _insert_judgment, _insert_submission, _make_language

pytestmark = pytest.mark.asyncio

_PASSWORD = "StrongPass1!"
STRATEGIES = [ProblemValidatorType.INTERACTIVE, ProblemValidatorType.OUTPUT_CHECKER]


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


async def _scene(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    strategy: ProblemValidatorType,
    *,
    cases: int = 3,
    email: str,
) -> tuple[AsyncClient, str, AsyncMock]:
    """An enabled, judgeable problem of ``strategy`` with an active checker/validator and one settled WA."""
    app = build_admin_app(session)
    owner = await create_user(session, email=email, role=ArenaRole.ARENA_JUDGE, can_edit=True)
    owner.password = _PASSWORD
    await session.commit()
    problem_id = await _make_problem(session, owner.id, validator_type=strategy, cases=cases)
    language = await _make_language(session)
    session.add(
        ArenaProblemCustomValidator(
            validator_type=strategy,
            problem_id=problem_id,
            active_language_id=language.id,
            active_source="print('ok')\n",
            active_state=CustomValidatorActiveState.VALID,
            active_validated_at=datetime.now(UTC),
        )
    )
    await session.execute(update(arena_problems).where(arena_problems.c.id == problem_id).values(enabled=True))
    submission_id = await _insert_submission(session, owner.id, problem_id, language.id)
    await _insert_judgment(session, submission_id, final_verdict="WA", status="DONE")
    await session.commit()

    enqueue = AsyncMock()
    monkeypatch.setattr("arena.routes.admin_problems.enqueue_arena_submission_job", enqueue)
    client = AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.20", 4321)),
        base_url="http://testserver",
        cookies={"arena_access_token": login_token(app, owner)},
        follow_redirects=False,
    )
    return client, problem_id, enqueue


async def _judgments(session: AsyncSession, problem_id: str) -> list[tuple[str, str, str | None]]:
    rows = await session.execute(
        select(
            arena_submission_judgments.c.id,
            arena_submission_judgments.c.status,
            arena_submission_judgments.c.final_verdict,
        )
        .select_from(arena_submission_judgments.join(arena_submissions))
        .where(arena_submissions.c.problem_id == problem_id)
        .order_by(arena_submission_judgments.c.created_at)
        .execution_options(populate_existing=True)
    )
    return [tuple(row) for row in rows]  # type: ignore[misc]


async def _validator_state(session: AsyncSession, problem_id: str) -> tuple[Any, ...]:
    table = arena_problem_custom_validators
    return tuple(
        (
            await session.execute(
                select(
                    table.c.active_state, table.c.active_source, table.c.active_language_id, table.c.candidate_token
                ).where(table.c.problem_id == problem_id)
            )
        ).one()
    )


async def _enabled(session: AsyncSession, problem_id: str) -> bool:
    return bool(await session.scalar(select(arena_problems.c.enabled).where(arena_problems.c.id == problem_id)))


def _single(strategy: ProblemValidatorType, data: bytes, reference: bytes | None) -> bytes:
    members = {"input.txt": data}
    if reference is not None and strategy is ProblemValidatorType.OUTPUT_CHECKER:
        members = {"in/0001.in": data, "reference/0001.ref": reference}
    return _zip(members)


async def _act(
    client: AsyncClient, session: AsyncSession, problem_id: str, strategy: ProblemValidatorType, action: str
) -> None:
    """Perform ``action`` and assert the change it was meant to commit."""
    case_ids = [case.id for case in await _cases(session, problem_id)]
    if action == "add":
        archive = _single(strategy, b"added-in\n", b"added-ref\n")
        response = await client.post(_page(problem_id) + "/upload", files={"tc_add_zip": ("c.zip", archive)})
        assert response.status_code == 303
        assert _on_disk(problem_id)["004.in"] == b"added-in\n"
    elif action == "bulk":
        members = {"001.in": b"bulk-1\n", "002.in": b"bulk-2\n"}
        if strategy is ProblemValidatorType.OUTPUT_CHECKER:
            members["reference/001.ref"] = b"bulk-ref\n"
        response = await client.post(_page(problem_id) + "/bulk", files={"tc_bulk_zip": ("all.zip", _zip(members))})
        assert response.status_code == 303
        disk = _on_disk(problem_id)
        assert (disk["001.in"], disk["002.in"], len(await _cases(session, problem_id))) == (b"bulk-1\n", b"bulk-2\n", 2)
    elif action in {"replace_input", "replace_reference", "remove_reference"}:
        reference = {"replace_input": b"out-2", "replace_reference": b"other-ref\n", "remove_reference": None}[action]
        data = b"in-2" if action != "replace_input" else b"new-in-2\n"
        archive = _single(strategy, data, reference)
        response = await client.post(
            _page(problem_id) + f"/{case_ids[1]}/replace", files={"zip_file": ("c.zip", archive)}
        )
        assert response.status_code == 303
        disk = _on_disk(problem_id)
        assert disk["002.in"] == data
        if action == "replace_reference":
            assert disk["002.ref"] == b"other-ref\n"
        elif action == "remove_reference":
            assert "002.ref" not in disk
    elif action == "add_reference":
        await _act(client, session, problem_id, strategy, "remove_reference")
        archive = _single(strategy, b"in-2", b"fresh-ref\n")
        response = await client.post(
            _page(problem_id) + f"/{case_ids[1]}/replace", files={"zip_file": ("c.zip", archive)}
        )
        assert response.status_code == 303
        assert _on_disk(problem_id)["002.ref"] == b"fresh-ref\n"
    elif action in {"upload_reference", "delete_reference"}:
        # Issue #13: the reference alone, through its own routes.
        base = f"/admin/problems/{problem_id}/judgment/test-cases/{case_ids[1]}/reference"
        if action == "upload_reference":
            response = await client.post(base, files={"reference_file": ("r.txt", b"routed-ref\n")})
        else:
            response = await client.post(base + "/delete")
        assert response.status_code == 303
        disk = _on_disk(problem_id)
        assert disk["002.in"] == b"in-2"
        if action == "upload_reference":
            assert disk["002.ref"] == b"routed-ref\n"
        else:
            assert "002.ref" not in disk
    elif action == "move":
        response = await client.post(f"/admin/problems/{problem_id}/testcases/{case_ids[2]}/move?new_ordinal=1")
        assert response.status_code == 200
        # The returned list fragment shows the new order.
        positions = [response.text.index(case_id) for case_id in (case_ids[2], case_ids[0], case_ids[1])]
        assert positions == sorted(positions)
        assert [case.id for case in await _cases(session, problem_id)] == [case_ids[2], case_ids[0], case_ids[1]]
    elif action == "delete":
        response = await client.post(_page(problem_id) + f"/{case_ids[0]}/delete")
        assert response.status_code == 303
        assert [case.id for case in await _cases(session, problem_id)] == case_ids[1:]
    else:  # pragma: no cover - a typo in the parametrization
        raise AssertionError(action)


_COMMON_ACTIONS = ["add", "bulk", "replace_input", "move", "delete"]
_CHECKER_ACTIONS = ["replace_reference", "remove_reference", "add_reference", "upload_reference", "delete_reference"]


@pytest.mark.parametrize(
    ("strategy", "action"),
    [(strategy, action) for strategy in STRATEGIES for action in _COMMON_ACTIONS]
    + [(ProblemValidatorType.OUTPUT_CHECKER, action) for action in _CHECKER_ACTIONS],
)
async def test_a_case_change_touches_nothing_but_the_cases(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, strategy: ProblemValidatorType, action: str
) -> None:
    client, problem_id, enqueue = await _scene(
        session, monkeypatch, strategy, email=f"{action}-{strategy.value}@t.example"
    )
    judgments_before = await _judgments(session, problem_id)
    validator_before = await _validator_state(session, problem_id)

    async with client:
        await _act(client, session, problem_id, strategy, action)
        pages = ["test-cases", "interactions" if strategy is ProblemValidatorType.INTERACTIVE else "validator"]
        rendered = [await client.get(_page(problem_id, page)) for page in pages]

    assert await _judgments(session, problem_id) == judgments_before, "no judgment is superseded or added"
    enqueue.assert_not_awaited()
    assert await _validator_state(session, problem_id) == validator_before, "the active validator stays as it was"
    assert await _enabled(session, problem_id), "a still-judgeable problem stays enabled"
    for page in rendered:
        assert page.status_code == 200
        assert "You must rejudge all submissions after changing judgment data." in page.text
        assert f"/admin/problems/{problem_id}/rejudge-all" in page.text


@pytest.mark.parametrize(
    ("strategy", "cases", "delete_index", "stays_enabled"),
    [
        # The last secret case of an interactive problem: unjudgeable, so it is disabled.
        (ProblemValidatorType.INTERACTIVE, 1, 0, False),
        # A checker's last case of any kind: unjudgeable.
        (ProblemValidatorType.OUTPUT_CHECKER, 1, 0, False),
        # A checker left with only its sample case still judges.
        (ProblemValidatorType.OUTPUT_CHECKER, 2, 1, True),
    ],
)
async def test_only_a_change_that_leaves_the_problem_unjudgeable_disables_it(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    strategy: ProblemValidatorType,
    cases: int,
    delete_index: int,
    stays_enabled: bool,
) -> None:
    client, problem_id, enqueue = await _scene(
        session, monkeypatch, strategy, cases=cases, email=f"m2-{strategy.value}-{cases}@t.example"
    )
    judgments_before = await _judgments(session, problem_id)
    validator_before = await _validator_state(session, problem_id)
    target = (await _cases(session, problem_id))[delete_index].id

    async with client:
        response = await client.post(_page(problem_id) + f"/{target}/delete")

    assert response.status_code == 303
    assert len(await _cases(session, problem_id)) == cases - 1
    assert await _enabled(session, problem_id) is stays_enabled
    assert await _judgments(session, problem_id) == judgments_before
    assert await _validator_state(session, problem_id) == validator_before
    enqueue.assert_not_awaited()


async def _audits(session: AsyncSession) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(security_events.c["metadata"]).where(security_events.c.event_type == "admin_action")
    )
    return [row[0] for row in rows]


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_rejudge_all_requires_the_password_and_queues_only_settled_submissions(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, strategy: ProblemValidatorType
) -> None:
    monkeypatch.setattr(arena_settings, "REJUDGE_COOLDOWN_SECONDS", 0)
    client, problem_id, enqueue = await _scene(session, monkeypatch, strategy, email=f"rj-{strategy.value}@t.example")
    owner_id = await session.scalar(select(arena_problems.c.owner_id).where(arena_problems.c.id == problem_id))
    language_id = await session.scalar(
        select(arena_submissions.c.language_id).where(arena_submissions.c.problem_id == problem_id)
    )
    running = await _insert_submission(session, owner_id, problem_id, language_id)
    await _insert_judgment(session, running, final_verdict=None, status="JUDGING")
    await session.commit()
    url = f"/admin/problems/{problem_id}/rejudge-all"

    async with client:
        refused = await client.post(url, data={"password": "wrong"})
        assert refused.status_code == 303
        enqueue.assert_not_awaited()
        assert {status for _id, status, _v in await _judgments(session, problem_id)} == {"DONE", "JUDGING"}

        accepted = await client.post(url, data={"password": _PASSWORD})

    assert accepted.status_code == 303
    assert enqueue.await_count == 1
    job = enqueue.await_args_list[0].args[1]
    assert job.problem_id == problem_id and job.submission_id != running
    statuses = sorted(status for _id, status, _v in await _judgments(session, problem_id))
    assert statuses == ["JUDGING", "QUEUED", "SUPERSEDED"]
    audits = await _audits(session)
    assert [(audit["action"], audit["detail"]) for audit in audits] == [("rejudge_all", "queued=1 skipped_in_flight=1")]


@pytest.mark.parametrize(
    ("role", "can_edit", "owns", "expected"),
    [
        (ArenaRole.ARENA_ADMIN, False, False, 303),
        (ArenaRole.ARENA_JUDGE, True, True, 303),
        (ArenaRole.ARENA_JUDGE, True, False, 404),
        (ArenaRole.ARENA_JUDGE, False, True, 403),
    ],
)
async def test_only_an_admin_or_the_owning_editor_can_rejudge(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    role: ArenaRole,
    can_edit: bool,
    owns: bool,
    expected: int,
) -> None:
    monkeypatch.setattr(arena_settings, "REJUDGE_COOLDOWN_SECONDS", 0)
    _owner_client, problem_id, enqueue = await _scene(
        session,
        monkeypatch,
        ProblemValidatorType.OUTPUT_CHECKER,
        email=f"perm-owner-{role.value}-{can_edit}-{owns}@t.example",
    )
    await _owner_client.aclose()
    actor = await create_user(
        session, email=f"perm-actor-{role.value}-{can_edit}-{owns}@t.example", role=role, can_edit=can_edit
    )
    actor.password = _PASSWORD
    if owns:
        await session.execute(update(arena_problems).where(arena_problems.c.id == problem_id).values(owner_id=actor.id))
    await session.commit()
    app = build_admin_app(session)
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.21", 4321)),
        base_url="http://testserver",
        cookies={"arena_access_token": login_token(app, actor)},
        follow_redirects=False,
    ) as client:
        response = await client.post(f"/admin/problems/{problem_id}/rejudge-all", data={"password": _PASSWORD})

    assert response.status_code == expected
    queued = await session.scalar(
        select(func.count())
        .select_from(arena_submission_judgments.join(arena_submissions))
        .where(arena_submissions.c.problem_id == problem_id, arena_submission_judgments.c.status == "QUEUED")
    )
    if expected == 303:
        assert enqueue.await_count == 1 and queued == 1
    else:
        enqueue.assert_not_awaited()
        assert queued == 0
