#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authorized queries and evidence of the similarity report (#306).

Covers the routes of ``arena/routes/problem_sets_similarity.py``, the services of
``arena/services/similarity_report`` and the similarity origin of the submission
detail, source download and teacher-feedback routes. Results are fixtures: the
engine never runs here.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.dependencies.export_rate_limit import arena_teacher_report_rate_limit
from arena.models.arena_classes import ArenaClass
from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.routes.problem_sets_report import router as report_router
from arena.routes.problem_sets_similarity import router as similarity_router
from arena.services.similarity_report.pair_diff import build_pair_diff
from arena.services.similarity_report.parameters import parse_reading_parameters
from arena.services.source_evolution_diff import MAX_DIFF_SOURCE_BYTES
from shared.db_schema.arena import (
    arena_class_memberships,
    arena_problem_set_membership_snapshots,
    arena_problem_set_problems,
    arena_similarity_pairs,
    arena_similarity_runs,
    arena_submission_judgments,
    arena_submission_teacher_feedback,
    arena_submissions,
)
from shared.enumerations import ArenaClassMembershipStatus, ArenaRole
from shared.services.similarity_reading import ReadingParameterError
from tests.arena.test_arena_teacher_feedback import (
    _build_app,
    _login,
    _make_class,
    _make_problem,
    _make_set,
    _make_user,
)
from web.models.language import Language

_NOW = datetime.now(UTC)
_T0 = _NOW - timedelta(days=3)
_SECRET = "<script>alert('xss')</script>"


class _Scene:
    """A closed, analysed set with three students and two problems.

    Ana and Bia are alike on both problems; Caio matches nobody.
    """

    teacher: ArenaUser
    other_teacher: ArenaUser
    admin: ArenaUser
    ana: ArenaUser
    bia: ArenaUser
    caio: ArenaUser
    lang: Language
    problem_1: ArenaProblem
    problem_2: ArenaProblem
    arena_class: ArenaClass
    pset: ArenaProblemSet
    subs: dict[tuple[str, str], str]

    def base(self, *, class_id: str | None = None, set_id: str | None = None) -> str:
        return f"/classes/{class_id or self.arena_class.id}/problem-sets/{set_id or self.pset.id}/similarity"

    def pair_url(self, problem: ArenaProblem, first: ArenaUser, second: ArenaUser, query: str = "") -> str:
        low, high = sorted((first.id, second.id))
        suffix = f"?{query}" if query else ""
        return f"{self.base()}/problems/{problem.id}/pairs/{low}/{high}{suffix}"


async def _submission(
    session: AsyncSession,
    scene: _Scene,
    user: ArenaUser,
    problem: ArenaProblem,
    source: str,
    *,
    minute: int = 0,
    verdict: str | None = "WA",
    language_id: str | None = None,
    set_id: str | None = "",
    size: int | None = None,
) -> str:
    sub_id = str(uuid.uuid4())
    encoded = source.encode("utf-8")
    await session.execute(
        insert(arena_submissions).values(
            id=sub_id,
            user_id=user.id,
            problem_id=problem.id,
            language_id=language_id or scene.lang.id,
            source_code=source,
            source_hash=hashlib.sha256(encoded).hexdigest(),
            source_size_bytes=size if size is not None else len(encoded),
            problem_set_id=scene.pset.id if set_id == "" else set_id,
            created_at=_T0 + timedelta(minutes=minute),
        )
    )
    if verdict is not None:
        await session.execute(
            insert(arena_submission_judgments).values(
                id=str(uuid.uuid4()),
                submission_id=sub_id,
                status="DONE",
                final_verdict=verdict,
                autojudge_verdict=verdict,
            )
        )
    await session.commit()
    return sub_id


async def _store_pair(
    session: AsyncSession, scene: _Scene, problem: ArenaProblem, first: ArenaUser, second: ArenaUser, score: float
) -> None:
    low, high = sorted((first, second), key=lambda user: user.id)
    await session.execute(
        insert(arena_similarity_pairs).values(
            problem_set_id=scene.pset.id,
            problem_id=problem.id,
            user_low_id=low.id,
            user_high_id=high.id,
            score=score,
            submission_low_id=scene.subs[(low.id, problem.id)],
            submission_high_id=scene.subs[(high.id, problem.id)],
        )
    )
    await session.commit()


async def _scene(session: AsyncSession, *, run: str | None = "completed", pairs: bool = True) -> _Scene:
    scene = _Scene()
    scene.teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE, prefix="teacher")
    scene.other_teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE, prefix="other")
    scene.admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN, prefix="admin")
    scene.ana = await _make_user(session, prefix="ana")
    scene.bia = await _make_user(session, prefix="bia")
    scene.caio = await _make_user(session, prefix="caio")
    for user, name in ((scene.ana, "Ana"), (scene.bia, "Bia"), (scene.caio, "Caio")):
        await session.execute(update(ArenaUser).where(ArenaUser.id == user.id).values(nome=name))
    scene.lang = Language(
        id="python3",
        name="Python 3",
        icon="devicon-python-plain",
        compile_image="noca/test:compile",
        run_image="noca/test:run",
        compile_cmd=["true"],
        run_cmd=["true"],
        source_filename="sol.py",
        artifact_path="/sandbox/sol.py",
        artifact_is_source=True,
        compile_timeout_s=10.0,
        active=True,
    )
    session.add(scene.lang)
    scene.problem_1 = await _make_problem(session, scene.teacher)
    scene.problem_2 = await _make_problem(session, scene.teacher)
    scene.arena_class = await _make_class(session, scene.teacher)
    scene.pset = await _make_set(session, scene.arena_class)
    frozen_at = _NOW - timedelta(days=1)
    await session.execute(
        update(ArenaProblemSet)
        .where(ArenaProblemSet.id == scene.pset.id)
        .values(deadline=_NOW - timedelta(days=2), membership_frozen_at=frozen_at)
    )
    for problem in (scene.problem_1, scene.problem_2):
        await session.execute(
            insert(arena_problem_set_problems).values(problem_set_id=scene.pset.id, problem_id=problem.id)
        )
        await session.execute(
            insert(arena_problem_set_membership_snapshots).values(
                problem_set_id=scene.pset.id,
                snapshot_problem_key=problem.id,
                problem_id=problem.id,
                arena_number=problem.arena_number,
                title=problem.title,
                snapshot_at=frozen_at,
            )
        )
    for user in (scene.ana, scene.bia, scene.caio):
        await session.execute(
            insert(arena_class_memberships).values(
                class_id=scene.arena_class.id,
                user_id=user.id,
                event_date=date.today() - timedelta(days=20),
                status=ArenaClassMembershipStatus.ACTIVE.value,
            )
        )
    await session.commit()
    scene.subs = {}
    for index, user in enumerate((scene.ana, scene.bia, scene.caio)):
        for problem in (scene.problem_1, scene.problem_2):
            source = f"print({index})\n" if user is scene.caio else f"a = 1\nb = 2\nprint(a + b)  # {user.id[:4]}\n"
            if user is scene.ana and problem is scene.problem_1:
                source = f"{_SECRET}\nvalue = 1\n"
            scene.subs[(user.id, problem.id)] = await _submission(
                session, scene, user, problem, source, minute=index * 10
            )
    if run is not None:
        await session.execute(
            insert(arena_similarity_runs).values(
                problem_set_id=scene.pset.id,
                status=run,
                generation="0:test",
                membership_frozen_at=frozen_at,
                started_at=_NOW - timedelta(hours=1),
                finished_at=_NOW - timedelta(minutes=30),
                dolos_version="2.9.3" if run == "completed" else None,
                engine_adapter_version=1 if run == "completed" else None,
                engine_parameters={"k": 23} if run == "completed" else None,
                analyzed_submission_count=6,
                unsupported_submission_count=2,
                uncomparable_submission_count=0,
                failure_code=None if run == "completed" else "DolosFailed",
                failure_message=None if run == "completed" else "boom",
            )
        )
        await session.commit()
        if run == "completed" and pairs:
            for problem in (scene.problem_1, scene.problem_2):
                await _store_pair(session, scene, problem, scene.ana, scene.bia, 0.95)
                await _store_pair(session, scene, problem, scene.ana, scene.caio, 0.2)
                await _store_pair(session, scene, problem, scene.bia, scene.caio, 0.3)
    return scene


def _client(session: AsyncSession, user: ArenaUser | None) -> AsyncClient:
    app: FastAPI = _build_app(session)
    app.include_router(similarity_router)
    app.include_router(report_router)

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False)
    if user is not None:
        _login(client, app, user)
    return client


async def _get(session: AsyncSession, user: ArenaUser | None, url: str) -> Response:
    async with _client(session, user) as client:
        return await client.get(url)


async def _counts(session: AsyncSession) -> tuple[int, int, int]:
    return (
        int(await session.scalar(select(func.count()).select_from(arena_similarity_runs)) or 0),
        int(await session.scalar(select(func.count()).select_from(arena_similarity_pairs)) or 0),
        int(await session.scalar(select(func.count()).select_from(arena_submissions)) or 0),
    )


async def _set_membership(session: AsyncSession, scene: _Scene, user: ArenaUser, status: str, day: int) -> None:
    await session.execute(
        insert(arena_class_memberships).values(
            class_id=scene.arena_class.id,
            user_id=user.id,
            event_date=date.today() - timedelta(days=day),
            status=status,
        )
    )
    await session.commit()


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


async def test_teacher_and_admin_read_every_route(session: AsyncSession) -> None:
    scene = await _scene(session)
    urls = [
        scene.base(),
        f"{scene.base()}/data",
        f"{scene.base()}/problems/{scene.problem_1.id}",
        scene.pair_url(scene.problem_1, scene.ana, scene.bia),
    ]
    for user in (scene.teacher, scene.admin):
        for url in urls:
            response = await _get(session, user, url)
            assert response.status_code == 200, (user.role, url)
            assert response.headers["cache-control"] == "private, no-store"


async def test_students_other_teachers_and_guests_are_refused_everywhere(session: AsyncSession) -> None:
    scene = await _scene(session)
    urls = [
        scene.base(),
        f"{scene.base()}/data",
        f"{scene.base()}/problems/{scene.problem_1.id}",
        scene.pair_url(scene.problem_1, scene.ana, scene.bia),
    ]
    for url in urls:
        assert (await _get(session, scene.ana, url)).status_code == 403
        assert (await _get(session, scene.other_teacher, url)).status_code == 403
        guest = await _get(session, None, url)
        assert guest.status_code in {302, 303, 307}
        assert "similarity" not in guest.headers.get("location", "").split("?next=")[0]


async def test_a_set_of_another_class_is_not_found_even_for_an_admin(session: AsyncSession) -> None:
    scene = await _scene(session)
    other_class = await _make_class(session, scene.teacher)

    for user in (scene.teacher, scene.admin):
        response = await _get(session, user, scene.base(class_id=other_class.id))
        assert response.status_code == 404
        data = await _get(session, user, f"{scene.base(class_id=other_class.id)}/data")
        assert data.status_code == 404


async def test_an_open_or_undated_set_has_no_report(session: AsyncSession) -> None:
    scene = await _scene(session)
    for deadline in (_NOW + timedelta(days=1), None):
        await session.execute(
            update(ArenaProblemSet).where(ArenaProblemSet.id == scene.pset.id).values(deadline=deadline)
        )
        await session.commit()
        assert (await _get(session, scene.teacher, scene.base())).status_code == 404
        assert (await _get(session, scene.admin, f"{scene.base()}/data")).status_code == 404


async def test_a_reopened_list_refuses_an_old_pair_url(session: AsyncSession) -> None:
    scene = await _scene(session)
    url = scene.pair_url(scene.problem_1, scene.ana, scene.bia)
    assert (await _get(session, scene.teacher, url)).status_code == 200
    await session.execute(
        update(ArenaProblemSet)
        .where(ArenaProblemSet.id == scene.pset.id)
        .values(deadline=_NOW + timedelta(days=1), membership_frozen_at=None)
    )
    await session.commit()

    assert (await _get(session, scene.teacher, url)).status_code == 404


# ---------------------------------------------------------------------------
# Availability states
# ---------------------------------------------------------------------------


async def test_an_expired_unfrozen_set_is_awaiting_analysis_not_an_error(session: AsyncSession) -> None:
    scene = await _scene(session, run=None)
    await session.execute(
        update(ArenaProblemSet).where(ArenaProblemSet.id == scene.pset.id).values(membership_frozen_at=None)
    )
    await session.commit()

    response = await _get(session, scene.teacher, f"{scene.base()}/data")

    assert response.status_code == 200
    assert response.json()["state"] == "awaiting_analysis"
    assert response.json()["reading"] is None
    page = await _get(session, scene.teacher, scene.base())
    assert page.status_code == 200 and 'data-similarity-state="awaiting_analysis"' in page.text


async def test_a_frozen_set_without_a_run_is_awaiting_analysis(session: AsyncSession) -> None:
    scene = await _scene(session, run=None)
    body = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()
    assert body["state"] == "awaiting_analysis"


async def test_a_failed_run_makes_the_report_unavailable(session: AsyncSession) -> None:
    scene = await _scene(session, run="failed")
    body = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()
    assert body["state"] == "unavailable"
    assert body["analysis"]["failure_code"] == "DolosFailed"
    assert "boom" not in str(body)
    assert (
        await _get(session, scene.teacher, scene.pair_url(scene.problem_1, scene.ana, scene.bia))
    ).status_code == 404


async def test_a_completed_run_without_pairs_is_informatively_empty(session: AsyncSession) -> None:
    scene = await _scene(session, pairs=False)
    body = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()
    assert body["state"] == "empty"
    assert body["reading"] is None


async def test_analysis_facts_are_labelled_as_the_analysed_set(session: AsyncSession) -> None:
    scene = await _scene(session)
    body = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()

    analysis = body["analysis"]
    assert analysis["engine_version"] == "2.9.3"
    assert analysis["analyzed_set"]["ignored_unsupported_language"] == 2
    assert "not filtered by current enrolment" in analysis["analyzed_set"]["scope"]
    assert analysis["finished_at"]


# ---------------------------------------------------------------------------
# Reading parameters and the JSON contract
# ---------------------------------------------------------------------------


async def test_default_reading_groups_the_recurring_pair(session: AsyncSession) -> None:
    scene = await _scene(session)
    body = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()

    reading = body["reading"]
    assert reading["parameters"]["threshold"] == 0.9
    assert reading["parameters"]["n_mode"] == "auto"
    assert reading["parameters"]["n"] == 2
    assert [sorted(group["members"]) for group in reading["groups"]] == [sorted([scene.ana.id, scene.bia.id])]
    names = {item["user_id"]: item["name"] for item in reading["participants"]}
    assert names == {scene.ana.id: "Ana", scene.bia.id: "Bia", scene.caio.id: "Caio"}
    edge = reading["groups"][0]["edges"][0]
    assert edge["count"] == 2 and len(edge["evidence"]) == 2
    ids = [person["user_id"] for person in reading["participants"]]
    states = {(ids[item[0]], ids[item[1]]): item for item in reading["aggregate"]}
    low, high = sorted((scene.ana.id, scene.caio.id))
    assert states[(low, high)][2] == 0 and states[(low, high)][3] == 2


async def test_json_carries_no_source_and_no_submission_identifier(session: AsyncSession) -> None:
    scene = await _scene(session)
    for url in (f"{scene.base()}/data", f"{scene.base()}/problems/{scene.problem_1.id}"):
        text = (await _get(session, scene.teacher, url)).text
        assert "alert(" not in text and "value = 1" not in text
        assert not any(sub_id in text for sub_id in scene.subs.values())


async def test_matrices_of_every_available_problem_ignore_the_selection(session: AsyncSession) -> None:
    scene = await _scene(session)
    url = f"{scene.base()}/data?problems={scene.problem_1.id}"
    body = (await _get(session, scene.teacher, url)).json()

    readings = {item["problem_id"]: item for item in body["reading"]["problem_readings"]}
    assert set(readings) == {scene.problem_1.id, scene.problem_2.id}
    assert readings[scene.problem_1.id]["selected"] is True
    assert readings[scene.problem_2.id]["selected"] is False
    assert readings[scene.problem_2.id]["cells"]
    assert body["reading"]["parameters"]["groups_applicable"] is False
    assert body["reading"]["groups"] == []


async def test_an_explicitly_empty_selection_differs_from_an_omitted_one(session: AsyncSession) -> None:
    scene = await _scene(session)
    omitted = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()["reading"]["parameters"]
    empty = (await _get(session, scene.teacher, f"{scene.base()}/data?problems=")).json()["reading"]["parameters"]

    assert len(omitted["problems"]) == 2
    assert empty["problems"] == []
    assert empty["groups_applicable"] is False


async def test_invalid_parameters_are_rejected(session: AsyncSession) -> None:
    scene = await _scene(session)
    cases = {
        "problems=" + str(uuid.uuid4()): "unknown_problem",
        "threshold=1.5": "invalid_threshold",
        "threshold=nan": "invalid_threshold",
        "threshold=inf": "invalid_threshold",
        "threshold=abc": "invalid_threshold",
        "n=1": "invalid_minimum_problems",
        "n=2.5": "invalid_minimum_problems",
        "n=x": "invalid_minimum_problems",
    }
    for query, code in cases.items():
        response = await _get(session, scene.teacher, f"{scene.base()}/data?{query}")
        assert response.status_code == 422, query
        assert response.json()["detail"]["error"] == code
        page = await _get(session, scene.teacher, f"{scene.base()}?{query}")
        assert page.status_code == 422


async def test_manual_n_is_capped_but_stays_manual(session: AsyncSession) -> None:
    scene = await _scene(session)
    body = (await _get(session, scene.teacher, f"{scene.base()}/data?n=7&threshold=0.5")).json()

    parameters = body["reading"]["parameters"]
    assert parameters["n_mode"] == "manual" and parameters["n_requested"] == 7 and parameters["n"] == 2
    assert parameters["query"]["n"] == "7"
    assert parameters["threshold"] == 0.5


async def test_changing_filters_writes_nothing(session: AsyncSession) -> None:
    scene = await _scene(session)
    before = await _counts(session)

    for query in ("", "?threshold=0.1", "?problems=", f"?problems={scene.problem_1.id}&n=2"):
        assert (await _get(session, scene.teacher, f"{scene.base()}/data{query}")).status_code == 200

    assert await _counts(session) == before


async def test_removing_and_reinstating_a_student_changes_the_next_read(session: AsyncSession) -> None:
    scene = await _scene(session)
    before = await _counts(session)

    await _set_membership(session, scene, scene.bia, ArenaClassMembershipStatus.REMOVED.value, 1)
    removed = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()["reading"]
    await _set_membership(session, scene, scene.bia, ArenaClassMembershipStatus.ACTIVE.value, 0)
    back = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()["reading"]

    assert {item["user_id"] for item in removed["participants"]} == {scene.ana.id, scene.caio.id}
    assert removed["groups"] == []
    assert len(back["participants"]) == 3 and len(back["groups"]) == 1
    assert await _counts(session) == before


async def test_active_members_without_submissions_are_in_the_matrix(session: AsyncSession) -> None:
    scene = await _scene(session)
    silent = await _make_user(session, prefix="silent")
    await _set_membership(session, scene, silent, ArenaClassMembershipStatus.ACTIVE.value, 1)

    reading = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()["reading"]

    assert silent.id in {item["user_id"] for item in reading["participants"]}
    cells = reading["problem_readings"][0]["cells"]
    silent_index = next(i for i, person in enumerate(reading["participants"]) if person["user_id"] == silent.id)
    assert cells and all(silent_index not in cell[:2] for cell in cells)


async def test_median_and_typical_size_use_every_eligible_attempt(session: AsyncSession) -> None:
    scene = await _scene(session)
    baseline = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()["reading"]["problem_readings"]
    baseline_size = next(item for item in baseline if item["problem_id"] == scene.problem_1.id)["typical_size_bytes"]
    # Extra attempts that are nobody's witness, plus one in an unsupported language and one private.
    for minute, size in ((50, 5000), (51, 6000), (52, 7000)):
        await _submission(session, scene, scene.caio, scene.problem_1, "x", minute=minute, size=size)
    await _submission(session, scene, scene.caio, scene.problem_1, "x", language_id="other", size=999999)

    body = (await _get(session, scene.teacher, f"{scene.base()}/problems/{scene.problem_1.id}")).json()

    reading = body["reading"]
    assert reading["typical_size_bytes"] > baseline_size
    assert reading["median_score"] == 0.3
    assert reading["scale_state"] == "contrast"


async def test_a_purged_problem_is_unavailable_and_never_a_zero(session: AsyncSession) -> None:
    scene = await _scene(session)
    await session.execute(
        update(arena_problem_set_membership_snapshots)
        .where(arena_problem_set_membership_snapshots.c.snapshot_problem_key == scene.problem_2.id)
        .values(problem_id=None)
    )
    await session.execute(
        arena_similarity_pairs.delete().where(arena_similarity_pairs.c.problem_id == scene.problem_2.id)
    )
    await session.commit()

    body = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()

    problems = {item["problem_id"]: item for item in body["problems"]}
    assert problems[scene.problem_2.id]["available"] is False
    readings = {item["problem_id"]: item for item in body["reading"]["problem_readings"]}
    assert readings[scene.problem_2.id]["available"] is False
    assert readings[scene.problem_2.id]["cells"] == []
    assert readings[scene.problem_2.id]["median_score"] is None
    purged = await _get(session, scene.teacher, f"{scene.base()}/problems/{scene.problem_2.id}")
    assert purged.status_code == 404


async def test_a_problem_outside_the_list_has_no_matrix(session: AsyncSession) -> None:
    scene = await _scene(session)
    foreign = await _make_problem(session, scene.teacher)
    response = await _get(session, scene.teacher, f"{scene.base()}/problems/{foreign.id}")
    assert response.status_code == 404


async def test_every_route_shares_the_existing_report_rate_limit(session: AsyncSession) -> None:
    del session
    routes = [route for route in similarity_router.routes if getattr(route, "dependencies", None) is not None]
    assert len(routes) == 4
    for route in routes:
        assert any(dep.dependency is arena_teacher_report_rate_limit for dep in route.dependencies)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Pair screen and witnesses
# ---------------------------------------------------------------------------


async def test_pair_screen_shows_both_full_sources_escaped_with_score_and_median(session: AsyncSession) -> None:
    scene = await _scene(session)
    response = await _get(session, scene.teacher, scene.pair_url(scene.problem_1, scene.ana, scene.bia))

    assert response.status_code == 200
    text = response.text
    assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in text
    assert "<script>alert('xss')" not in text
    assert "0.9500" in text and "0.3000" in text
    assert "sent first" in text
    assert "print(a + b)" in text
    assert text.count("Submission detail") == 2
    assert "back_context=similarity_pair" in text and "sim_peer=" in text


async def test_pair_url_requires_canonical_order_and_a_stored_pair(session: AsyncSession) -> None:
    scene = await _scene(session)
    low, high = sorted((scene.ana.id, scene.bia.id))
    swapped = f"{scene.base()}/problems/{scene.problem_1.id}/pairs/{high}/{low}"
    assert (await _get(session, scene.teacher, swapped)).status_code == 404
    same = f"{scene.base()}/problems/{scene.problem_1.id}/pairs/{low}/{low}"
    assert (await _get(session, scene.teacher, same)).status_code == 404
    stranger = await _make_user(session, prefix="stranger")
    unknown = scene.pair_url(scene.problem_1, scene.ana, stranger)
    assert (await _get(session, scene.teacher, unknown)).status_code == 404


async def test_a_participant_who_left_the_roster_cannot_be_opened(session: AsyncSession) -> None:
    scene = await _scene(session)
    url = scene.pair_url(scene.problem_1, scene.ana, scene.bia)
    assert (await _get(session, scene.teacher, url)).status_code == 200
    await _set_membership(session, scene, scene.ana, ArenaClassMembershipStatus.REMOVED.value, 1)

    assert (await _get(session, scene.teacher, url)).status_code == 404
    assert (await _get(session, scene.admin, url)).status_code == 404


async def test_pair_with_an_inconsistent_witness_is_not_shown(session: AsyncSession) -> None:
    scene = await _scene(session)
    private = await _submission(session, scene, scene.ana, scene.problem_1, "private", set_id=None)
    other_problem = scene.subs[(scene.ana.id, scene.problem_2.id)]
    wrong_owner = scene.subs[(scene.caio.id, scene.problem_1.id)]
    other_language = await _submission(session, scene, scene.ana, scene.problem_1, "x", language_id="other")
    low, high = sorted((scene.ana.id, scene.bia.id))
    url = scene.pair_url(scene.problem_1, scene.ana, scene.bia)
    ana_is_low = low == scene.ana.id
    column = "submission_low_id" if ana_is_low else "submission_high_id"
    for bad in (private, other_problem, wrong_owner, other_language):
        await session.execute(
            update(arena_similarity_pairs)
            .where(
                arena_similarity_pairs.c.problem_id == scene.problem_1.id,
                arena_similarity_pairs.c.user_low_id == low,
                arena_similarity_pairs.c.user_high_id == high,
            )
            .values({column: bad})
        )
        await session.commit()
        assert (await _get(session, scene.teacher, url)).status_code == 404, bad


async def test_the_earlier_witness_is_named_by_created_at_and_ties_are_simultaneous(session: AsyncSession) -> None:
    scene = await _scene(session)
    url = scene.pair_url(scene.problem_1, scene.ana, scene.bia)
    await session.execute(
        update(arena_submissions)
        .where(arena_submissions.c.id == scene.subs[(scene.bia.id, scene.problem_1.id)])
        .values(created_at=_T0)
    )
    await session.commit()

    page = (await _get(session, scene.teacher, url)).text

    assert "same instant" in page
    assert "sent first" not in page


async def test_multiple_and_missing_judgments_do_not_duplicate_or_hide_a_witness(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    stamp = _NOW - timedelta(hours=5)
    for verdict in ("WA", "AC"):
        await session.execute(
            insert(arena_submission_judgments).values(
                id=str(uuid.uuid4()),
                submission_id=witness,
                status="DONE",
                final_verdict=verdict,
                autojudge_verdict=verdict,
                created_at=stamp,
            )
        )
    await session.execute(
        arena_submission_judgments.delete().where(
            arena_submission_judgments.c.submission_id == scene.subs[(scene.bia.id, scene.problem_1.id)]
        )
    )
    await session.commit()

    response = await _get(session, scene.teacher, scene.pair_url(scene.problem_1, scene.ana, scene.bia))

    assert response.status_code == 200
    assert "no verdict" in response.text


# ---------------------------------------------------------------------------
# Pair diff
# ---------------------------------------------------------------------------


def test_diff_aligns_equal_replaced_and_one_sided_lines() -> None:
    diff = build_pair_diff("a\nb\nc\nd\n", "a\nB\nc\nd\ne\n")

    assert diff.status == "compared"
    kinds = [row.kind for row in diff.rows]
    assert kinds == ["equal", "replaced", "equal", "equal", "right_only"]
    assert (diff.replaced_lines, diff.left_only_lines, diff.right_only_lines) == (1, 0, 1)
    assert [line.text for line in diff.left_lines] == ["a", "b", "c", "d"]
    assert [line.number for line in diff.right_lines] == [1, 2, 3, 4, 5]


def test_identical_and_terminator_only_differences_are_reported() -> None:
    assert build_pair_diff("x\n", "x\n").status == "identical"
    crlf = build_pair_diff("x\ny\n", "x\r\ny\r\n")
    assert crlf.status == "compared" and crlf.terminators_differ and not crlf.replaced_lines


def test_an_oversized_source_is_never_truncated(session: AsyncSession) -> None:
    del session
    big = "line\n" * (MAX_DIFF_SOURCE_BYTES // 5 + 10)
    diff = build_pair_diff(big, "other\n")

    assert diff.status == "too_large" and not diff.compared and diff.rows == ()
    assert len(diff.left_lines) == big.count("\n")
    assert [line.text for line in diff.right_lines] == ["other"]


def test_a_too_repetitive_pair_keeps_both_sources_whole(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import arena.services.source_evolution_diff as module

    monkeypatch.setattr(module, "MAX_MATCH_WORK", 5)
    left = "}\nx\n" * 20
    right = "}\ny\n" * 20

    diff = build_pair_diff(left, right)

    assert diff.status == "too_repetitive"
    assert len(diff.left_lines) == 40 and len(diff.right_lines) == 40


# ---------------------------------------------------------------------------
# URL parameters
# ---------------------------------------------------------------------------


def test_parameter_parser_distinguishes_omitted_from_empty_and_accepts_repeats() -> None:
    assert parse_reading_parameters(problems=[], threshold=None, minimum_problems=None).problems is None
    assert parse_reading_parameters(problems=[""], threshold=None, minimum_problems=None).problems == ()
    parsed = parse_reading_parameters(problems=["a,b", "b", " c "], threshold="0.5", minimum_problems="3")
    assert parsed.problems == ("a", "b", "c")
    assert (parsed.threshold, parsed.minimum_problems) == (0.5, 3)
    assert parse_reading_parameters(problems=[], threshold=None, minimum_problems="auto").minimum_problems is None
    try:
        parse_reading_parameters(problems=[], threshold="nan", minimum_problems=None)
    except ReadingParameterError as exc:
        assert exc.code == "invalid_threshold"
    else:  # pragma: no cover
        raise AssertionError("nan must be rejected")


# ---------------------------------------------------------------------------
# Round trip through detail, download and feedback
# ---------------------------------------------------------------------------


def _witness_query(scene: _Scene, owner: ArenaUser, peer: ArenaUser, extra: str = "") -> str:
    base = (
        f"back_class_id={scene.arena_class.id}&back_set_id={scene.pset.id}&back_user_id={owner.id}"
        f"&back_context=similarity_pair&sim_peer={peer.id}"
    )
    return f"{base}&{extra}" if extra else base


async def test_detail_download_and_feedback_round_trip_keeps_the_reading(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    reading = "sim_problems=&sim_threshold=0.8&sim_n=2"
    query = _witness_query(scene, scene.ana, scene.bia, reading)

    async with _client(session, scene.teacher) as client:
        detail = await client.get(f"/submissions/{witness}?{query}")
        assert detail.status_code == 200
        back = parse_qs(urlparse(_back_href(detail.text)).query, keep_blank_values=True)
        assert back["threshold"] == ["0.8"] and back["n"] == ["2"]
        assert f"/problems/{scene.problem_1.id}/pairs/" in _back_href(detail.text)
        assert "sim_peer" in detail.text and "sim_threshold" in detail.text

        download = await client.get(f"/submissions/{witness}/source?{query}")
        assert download.status_code == 200 and download.text.startswith(_SECRET)

        feedback = await client.post(
            f"/submissions/{witness}/teacher-feedback",
            data={
                "feedback": "Look at this.",
                "back_class_id": scene.arena_class.id,
                "back_set_id": scene.pset.id,
                "back_user_id": scene.ana.id,
                "back_context": "similarity_pair",
                "sim_peer": scene.bia.id,
                "sim_problems": "",
                "sim_threshold": "0.8",
                "sim_n": "2",
            },
        )
        assert feedback.status_code == 303
        location = parse_qs(urlparse(feedback.headers["location"]).query)
        assert location["sim_peer"] == [scene.bia.id]
        assert location["sim_threshold"] == ["0.8"] and location["sim_n"] == ["2"]
        assert location["back_context"] == ["similarity_pair"]


def _back_href(page: str) -> str:
    import html
    import re

    match = re.search(r'href="([^"]*/pairs/[^"]*)"', page)
    assert match, "return link to the pair is missing"
    return html.unescape(match.group(1))


async def test_detail_survives_judgments_sharing_a_timestamp_through_the_similarity_origin(
    session: AsyncSession,
) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    stamp = _NOW - timedelta(hours=6)
    for verdict in ("WA", "AC"):
        await session.execute(
            insert(arena_submission_judgments).values(
                id=str(uuid.uuid4()),
                submission_id=witness,
                status="DONE",
                final_verdict=verdict,
                autojudge_verdict=verdict,
                created_at=stamp,
            )
        )
    await session.commit()
    query = _witness_query(scene, scene.ana, scene.bia)

    async with _client(session, scene.teacher) as client:
        assert (await client.get(f"/submissions/{witness}?{query}")).status_code == 200


async def test_a_response_keeps_the_roster_it_read_even_if_enrolment_changes_meanwhile(
    session: AsyncSession,
) -> None:
    from arena.services.similarity_report.availability import load_report_scope
    from arena.services.similarity_report.reading import build_report, read_roster
    from shared.services.similarity_reading import RequestedParameters

    scene = await _scene(session)
    scope = await load_report_scope(
        session,
        actor_id=scene.teacher.id,
        actor_role=scene.teacher.role,
        class_id=scene.arena_class.id,
        set_id=scene.pset.id,
        now=_NOW,
    )
    roster = await read_roster(session, scene.arena_class.id)
    # Enrolment changes after the roster statement and before the other reads.
    await _set_membership(session, scene, scene.bia, ArenaClassMembershipStatus.REMOVED.value, 1)

    report = await build_report(session, scope, RequestedParameters(), roster=roster)

    assert report.reading is not None
    universe = set(report.reading.participants)
    assert universe == set(roster)
    for problem in report.reading.problems:
        assert {user for cell in problem.cells for user in (cell.participant_low, cell.participant_high)} <= universe
    assert all(set(group.members) <= universe for group in report.reading.groups)
    assert len(report.reading.groups) == 1


async def test_a_similarity_context_does_not_authorize_unrelated_submissions(session: AsyncSession) -> None:
    scene = await _scene(session)
    # Caio's attempt is not a witness of the Ana-Bia pair, whatever the URL claims.
    caio = scene.subs[(scene.caio.id, scene.problem_1.id)]
    stray = _witness_query(scene, scene.caio, scene.ana)
    async with _client(session, scene.teacher) as client:
        # The Ana-Caio pair exists but this submission is Caio's witness for it: allowed.
        assert (await client.get(f"/submissions/{caio}?{stray}")).status_code == 200
        # A peer who is not paired with the owner on this problem is refused.
        stranger = await _make_user(session, prefix="stranger")
        bad = _witness_query(scene, scene.caio, stranger)
        assert (await client.get(f"/submissions/{caio}?{bad}")).status_code == 404
        assert (await client.get(f"/submissions/{caio}/source?{bad}")).status_code == 404
        # A real, stored pair does not open a submission that is not its witness.
        other = await _submission(session, scene, scene.ana, scene.problem_1, "second attempt", minute=99)
        spare = _witness_query(scene, scene.ana, scene.bia)
        assert (await client.get(f"/submissions/{other}?{spare}")).status_code == 404


async def test_old_context_is_refused_after_a_removal_or_reopening(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    query = _witness_query(scene, scene.ana, scene.bia)
    async with _client(session, scene.teacher) as client:
        assert (await client.get(f"/submissions/{witness}?{query}")).status_code == 200
        await _set_membership(session, scene, scene.bia, ArenaClassMembershipStatus.REMOVED.value, 1)
        assert (await client.get(f"/submissions/{witness}?{query}")).status_code == 404
        assert (await client.get(f"/submissions/{witness}/source?{query}")).status_code == 404


async def test_students_and_other_teachers_cannot_use_the_similarity_context(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    query = _witness_query(scene, scene.ana, scene.bia)
    for user in (scene.bia, scene.other_teacher):
        async with _client(session, user) as client:
            assert (await client.get(f"/submissions/{witness}?{query}")).status_code == 404
            assert (await client.get(f"/submissions/{witness}/source?{query}")).status_code == 404


async def test_the_owner_still_opens_their_own_submission_without_context(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    async with _client(session, scene.ana) as client:
        assert (await client.get(f"/submissions/{witness}")).status_code == 200
        junk = await client.get(f"/submissions/{witness}?back_context=similarity_pair&sim_peer={scene.bia.id}")
        assert junk.status_code == 200


def _feedback_form(scene: _Scene, text: str = "Look at this.") -> dict[str, str]:
    return {
        "feedback": text,
        "back_class_id": scene.arena_class.id,
        "back_set_id": scene.pset.id,
        "back_user_id": scene.ana.id,
        "back_context": "similarity_pair",
        "sim_peer": scene.bia.id,
    }


async def _feedback_rows(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(arena_submission_teacher_feedback)) or 0)


async def test_feedback_forms_opened_before_a_removal_change_nothing(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    async with _client(session, scene.teacher) as client:
        saved = await client.post(f"/submissions/{witness}/teacher-feedback", data=_feedback_form(scene))
        assert saved.status_code == 303
        assert await _feedback_rows(session) == 1

        await _set_membership(session, scene, scene.bia, ArenaClassMembershipStatus.REMOVED.value, 1)

        edited = await client.post(f"/submissions/{witness}/teacher-feedback", data=_feedback_form(scene, "Changed."))
        removed = await client.post(f"/submissions/{witness}/teacher-feedback/remove", data=_feedback_form(scene))

    assert edited.status_code == 404 and removed.status_code == 404
    stored = await session.scalar(select(arena_submission_teacher_feedback.c.feedback_text))
    assert stored == "Look at this."


async def test_feedback_forms_opened_before_a_reopening_change_nothing(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    await session.execute(
        update(ArenaProblemSet)
        .where(ArenaProblemSet.id == scene.pset.id)
        .values(deadline=_NOW + timedelta(days=1), membership_frozen_at=None)
    )
    await session.commit()

    async with _client(session, scene.teacher) as client:
        saved = await client.post(f"/submissions/{witness}/teacher-feedback", data=_feedback_form(scene))
        removed = await client.post(f"/submissions/{witness}/teacher-feedback/remove", data=_feedback_form(scene))

    assert saved.status_code == 404 and removed.status_code == 404
    assert await _feedback_rows(session) == 0


async def test_feedback_without_the_similarity_context_is_unaffected(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness = scene.subs[(scene.ana.id, scene.problem_1.id)]
    await _set_membership(session, scene, scene.bia, ArenaClassMembershipStatus.REMOVED.value, 1)
    form = _feedback_form(scene)
    form["back_context"] = "student_report"

    async with _client(session, scene.teacher) as client:
        assert (await client.post(f"/submissions/{witness}/teacher-feedback", data=form)).status_code == 303


async def test_the_unsupported_languages_of_the_analysed_set_are_listed_with_counts(session: AsyncSession) -> None:
    scene = await _scene(session)
    session.add(
        Language(
            id="rust",
            name="Rust",
            icon="devicon-rust-plain",
            compile_image="noca/test:compile",
            run_image="noca/test:run",
            compile_cmd=["true"],
            run_cmd=["true"],
            source_filename="sol.rs",
            artifact_path="/sandbox/sol.rs",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            active=True,
        )
    )
    await session.commit()
    for minute in (60, 61, 62):
        await _submission(session, scene, scene.ana, scene.problem_1, "fn main() {}", minute=minute, language_id="rust")
    await _submission(session, scene, scene.caio, scene.problem_2, "x", minute=63, language_id="unregistered")
    # Neither a private submission nor a supported one is an unsupported language of the set.
    await _submission(session, scene, scene.ana, scene.problem_1, "y", minute=64, language_id="rust", set_id=None)
    # Removing a student does not change what was analysed.
    await _set_membership(session, scene, scene.caio, ArenaClassMembershipStatus.REMOVED.value, 1)

    body = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()
    page = (await _get(session, scene.teacher, scene.base())).text

    listed = body["analysis"]["analyzed_set"]["unsupported_languages"]
    assert listed == [
        {"language_id": "rust", "name": "Rust", "submissions": 3},
        {"language_id": "unregistered", "name": "unregistered", "submissions": 1},
    ]
    assert "(Rust: 3, unregistered: 1)" in page


async def test_score_chips_show_the_number_and_keep_the_title_in_the_tooltip(session: AsyncSession) -> None:
    scene = await _scene(session)
    await session.execute(
        update(ArenaProblem).where(ArenaProblem.id == scene.problem_1.id).values(title="<b>Risky</b> title")
    )
    await session.execute(
        update(arena_problem_set_membership_snapshots)
        .where(arena_problem_set_membership_snapshots.c.snapshot_problem_key == scene.problem_1.id)
        .values(title="<b>Risky</b> title")
    )
    await session.commit()

    page = (await _get(session, scene.teacher, scene.base())).text

    # The visible label is only "#number"; the title is in the tooltip, escaped.
    assert f'<span class="arena-sim-score-problem">#{scene.problem_1.arena_number}</span>' in page
    assert f"#{scene.problem_1.arena_number}: &lt;b&gt;Risky&lt;/b&gt; title" in page
    assert "<b>Risky</b>" not in page
    assert f'title="#{scene.problem_2.arena_number}: {scene.problem_2.title}' in page


async def test_no_language_list_appears_when_nothing_was_ignored(session: AsyncSession) -> None:
    scene = await _scene(session)
    body = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()
    page = (await _get(session, scene.teacher, scene.base())).text

    assert body["analysis"]["analyzed_set"]["unsupported_languages"] == []
    assert "were ignored for an unsupported language." in page
    # The full stops hug the words: no stray space left by template formatting.
    assert "with Dolos 2.9.3.</span>" in page
    assert " UTC with Dolos" in page and "language ." not in page


async def test_groups_show_avatars_with_names_linking_to_the_student_report(session: AsyncSession) -> None:
    scene = await _scene(session)

    page = (await _get(session, scene.teacher, scene.base())).text

    report = f"/classes/{scene.arena_class.id}/problem-sets/{scene.pset.id}/report/student"
    for user, name in ((scene.ana, "Ana"), (scene.bia, "Bia")):
        assert f"{report}/{user.id}" in page
        assert f'title="{name}"' in page and f'aria-label="{name}"' in page
        assert f"/user/avatar/{user.id}?v=" in page
    # One table per group and one row per support edge; the badge style is gone.
    assert page.count("data-similarity-edges") == 1
    assert page.count("<tbody>") == 1 and page.count("<tr>") == 2  # header row + one edge
    assert "badge text-bg-secondary" not in page
    assert "arena-sim-people--overlap" not in page
    assert "Caio" not in page.split("data-similarity-group", 1)[1].split("Participants", 1)[0]


async def test_a_group_of_sixteen_or_more_overlaps_its_avatars(session: AsyncSession) -> None:
    scene = await _scene(session)
    previous = scene.bia
    for index in range(15):
        user = await _make_user(session, prefix=f"chain{index}")
        await _set_membership(session, scene, user, ArenaClassMembershipStatus.ACTIVE.value, 20)
        for problem in (scene.problem_1, scene.problem_2):
            scene.subs[(user.id, problem.id)] = await _submission(
                session, scene, user, problem, f"v = {index}\n", minute=100 + index
            )
        for problem in (scene.problem_1, scene.problem_2):
            await _store_pair(session, scene, problem, previous, user, 0.95)
        previous = user

    page = (await _get(session, scene.teacher, scene.base())).text

    assert "17 students" in page
    assert "arena-sim-people--overlap" in page
    assert page.count("data-similarity-edges") == 1
    assert page.count("<tbody>") == 1 and page.count("<tr>") == 1 + 16  # header + 16 edges


async def test_a_group_of_fifteen_keeps_its_avatars_side_by_side(session: AsyncSession) -> None:
    scene = await _scene(session)
    previous = scene.bia
    for index in range(13):
        user = await _make_user(session, prefix=f"chain{index}")
        await _set_membership(session, scene, user, ArenaClassMembershipStatus.ACTIVE.value, 20)
        for problem in (scene.problem_1, scene.problem_2):
            scene.subs[(user.id, problem.id)] = await _submission(
                session, scene, user, problem, f"v = {index}\n", minute=100 + index
            )
            await _store_pair(session, scene, problem, previous, user, 0.95)
        previous = user

    page = (await _get(session, scene.teacher, scene.base())).text

    assert "15 students" in page
    assert "arena-sim-people--overlap" not in page


async def test_pair_screen_marks_changed_lines_in_text_and_explains_the_marks(session: AsyncSession) -> None:
    scene = await _scene(session)
    witness_ana = scene.subs[(scene.ana.id, scene.problem_2.id)]
    witness_bia = scene.subs[(scene.bia.id, scene.problem_2.id)]
    await session.execute(
        update(arena_submissions)
        .where(arena_submissions.c.id == witness_ana)
        .values(source_code="a = 1\nb = 2\nc = 3\n")
    )
    await session.execute(
        update(arena_submissions)
        .where(arena_submissions.c.id == witness_bia)
        .values(source_code="a = 1\nbb = 2\nc = 3\nextra = 4\n")
    )
    await session.commit()

    page = (await _get(session, scene.teacher, scene.pair_url(scene.problem_2, scene.ana, scene.bia))).text

    assert "data-similarity-legend" in page
    assert "differs in place" in page and "only in the right source" in page
    assert "changed line" in page and "line only in this source" in page
    assert "arena-pair-replaced" in page and "arena-pair-right_only" in page
    assert "renamed identifiers" in page


async def test_pair_screen_has_no_legend_when_nothing_is_highlighted(session: AsyncSession) -> None:
    scene = await _scene(session)
    for user in (scene.ana, scene.bia):
        await session.execute(
            update(arena_submissions)
            .where(arena_submissions.c.id == scene.subs[(user.id, scene.problem_2.id)])
            .values(source_code="same\n")
        )
    await session.commit()

    page = (await _get(session, scene.teacher, scene.pair_url(scene.problem_2, scene.ana, scene.bia))).text

    assert "The two sources are identical" in page
    assert "data-similarity-legend" not in page


async def test_group_edges_say_which_side_was_registered_first(session: AsyncSession) -> None:
    scene = await _scene(session)
    low = min((scene.ana, scene.bia), key=lambda user: user.id)
    # Ana's attempts are the oldest in the scene, so she is the earlier side.
    expected = "low" if low.id == scene.ana.id else "high"

    reading = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()["reading"]
    evidence = reading["groups"][0]["edges"][0]["evidence"]

    assert {item["earlier"] for item in evidence} == {expected}
    assert not any(sub_id in str(reading) for sub_id in scene.subs.values())


async def test_group_edges_report_equal_registration_times_as_simultaneous(session: AsyncSession) -> None:
    scene = await _scene(session)
    for problem in (scene.problem_1, scene.problem_2):
        for user in (scene.ana, scene.bia):
            await session.execute(
                update(arena_submissions)
                .where(arena_submissions.c.id == scene.subs[(user.id, problem.id)])
                .values(created_at=_T0)
            )
    await session.commit()

    reading = (await _get(session, scene.teacher, f"{scene.base()}/data")).json()["reading"]

    evidence = reading["groups"][0]["edges"][0]["evidence"]
    assert {item["earlier"] for item in evidence} == {"simultaneous"}
