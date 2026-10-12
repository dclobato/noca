#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exercise the downloaded CSV, including historical and unavailable set blocks."""

from __future__ import annotations

import csv
import io
from datetime import timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from test_arena_class_full_report_service import (
    NOW,
    _enroll,
    _make_class,
    _make_language,
    _make_problem,
    _make_set,
    _make_user,
    _submit,
)
from test_arena_classes_routes import _build_app, _create_user, _token

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_lifecycle_service as lifecycle
from shared.db_schema.arena import arena_problem_set_verdict_count_snapshots, arena_problem_sets
from shared.enumerations import ArenaRole, Verdict
from shared.services.arena_problem_set_snapshots import snapshot_problem_set


async def _download_csv(session: AsyncSession, teacher: ArenaUser, class_id: str) -> bytes:
    """Download the report through the authenticated route."""
    await session.refresh(teacher, attribute_names=["auth_state"])
    app = _build_app(session)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, teacher)},
    ) as client:
        response = await client.get(f"/classes/{class_id}/problem-sets/report/csv")
    assert response.status_code == 200
    return response.content


@pytest.mark.asyncio
async def test_csv_aligns_mixed_verdicts_averages_and_unavailable_history(session: AsyncSession) -> None:
    """Every parsed value belongs to its header, for both students and averages."""
    teacher = await _create_user(
        session, name="Teacher", email="teacher-verdict-csv@test.example", role=ArenaRole.ARENA_JUDGE
    )
    heavy = await _make_user(session)
    light = await _make_user(session)
    heavy.nome = '=SUM(1), "Ána"'
    light.nome = "Bruno"
    language = await _make_language(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, heavy)
    await _enroll(session, arena_class, light)
    problem = await _make_problem(session, teacher)
    names = ['Lista, "Álgebra"', "Frozen", "Unavailable", "No attempts"]
    set_ids = [
        await _make_set(
            session, teacher, arena_class, name=name, deadline=NOW - timedelta(days=index + 1), problems=[problem]
        )
        for index, name in enumerate(names)
    ]
    live_counts = {
        Verdict.AC: 1,
        Verdict.PE: 2,
        Verdict.WA: 3,
        Verdict.TLE: 4,
        Verdict.MLE: 5,
        Verdict.OLE: 6,
        Verdict.RE: 7,
        Verdict.CE: 8,
    }
    for verdict, count in live_counts.items():
        for _ in range(count):
            await _submit(session, user=heavy, problem=problem, language=language, set_id=set_ids[0], verdict=verdict)
    await _submit(session, user=heavy, problem=problem, language=language, set_id=set_ids[0], verdict=None)
    for verdict in (Verdict.AC, Verdict.WA):
        await _submit(session, user=light, problem=problem, language=language, set_id=set_ids[0], verdict=verdict)
    for verdict in (Verdict.AC, Verdict.WA, Verdict.WA):
        await _submit(session, user=heavy, problem=problem, language=language, set_id=set_ids[1], verdict=verdict)
    for set_id in set_ids[1:]:
        await snapshot_problem_set(session, set_id=set_id, now=NOW)
    await session.execute(
        arena_problem_sets.update().where(arena_problem_sets.c.id == set_ids[2]).values(verdict_counts_frozen_at=None)
    )
    await session.execute(
        arena_problem_set_verdict_count_snapshots.delete().where(
            arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_ids[2]
        )
    )
    await session.commit()
    content = await _download_csv(session, teacher, arena_class.id)
    assert content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
    header = rows[0]
    assert len(set(header)) == len(header) == 81  # 6 AC columns and five 15-column blocks
    assert all(len(row) == len(header) for row in rows)
    assert header[:6] == ["Student", *(f"[{i}] {name}" for i, name in enumerate(names, 1)), "Total"]
    assert header[6:11] == [f"[1] {names[0]} - {label}" for label in ("Judged", "PE count", "PE %", "WA count", "WA %")]
    by_name = {row[0]: dict(zip(header, row, strict=True)) for row in rows[1:]}
    student = by_name["'" + heavy.nome]
    average = by_name["Class average"]
    assert student["Total"] == "50.0"  # Existing AC metric still counts problems.
    assert student[f"[1] {names[0]} - Judged"] == "36"
    for verdict, count in live_counts.items():
        if verdict == Verdict.AC:
            continue
        assert student[f"[1] {names[0]} - {verdict} count"] == str(count)
        assert student[f"[1] {names[0]} - {verdict} %"] == f"{100 * count / 36:.1f}"
    assert student["Total - Judged"] == "39"
    assert student["Total - WA count"] == "5"
    assert student["Total - WA %"] == "12.8"
    assert average[f"[1] {names[0]} - Judged"] == "19.0"
    assert average[f"[1] {names[0]} - WA count"] == "2.0"
    assert average[f"[1] {names[0]} - WA %"] == "10.5"
    assert average["[2] Frozen - Judged"] == "1.5"
    assert average["[2] Frozen - WA count"] == "1.0"
    assert average["[2] Frozen - WA %"] == "66.7"
    assert average["Total - Judged"] == "20.5"
    assert average["Total - WA count"] == "3.0"
    assert average["Total - WA %"] == "14.6"
    for row in by_name.values():
        assert all(row[label] == "" for label in header if label.startswith("[3] Unavailable - "))
        assert row["[4] No attempts - Judged"] in ("0", "0.0")
        for verdict in ("PE", "WA", "TLE", "MLE", "OLE", "RE", "CE"):
            assert row[f"[4] No attempts - {verdict} count"] in ("0", "0.0")
            assert row[f"[4] No attempts - {verdict} %"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("set_count", [0, 2])
async def test_csv_without_any_available_counts_has_empty_student_and_average_totals(
    session: AsyncSession, set_count: int
) -> None:
    """No sets and exclusively unbackfilled sets both leave submission totals unknown."""
    teacher = await _create_user(
        session, name="Teacher", email="teacher-no-counts@test.example", role=ArenaRole.ARENA_JUDGE
    )
    student = await _make_user(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    language = await _make_language(session)
    for index in range(set_count):
        set_id = await _make_set(
            session,
            teacher,
            arena_class,
            name=f"Legacy {index}",
            deadline=NOW - timedelta(days=index + 1),
            problems=[problem],
        )
        await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=Verdict.AC)
        await snapshot_problem_set(session, set_id=set_id, now=NOW)
        await session.execute(
            arena_problem_sets.update().where(arena_problem_sets.c.id == set_id).values(verdict_counts_frozen_at=None)
        )
        await session.execute(
            arena_problem_set_verdict_count_snapshots.delete().where(
                arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_id
            )
        )
    await session.commit()

    content = await _download_csv(session, teacher, arena_class.id)
    header, *rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
    assert len(rows) == 2
    for row in rows:
        assert len(row) == len(header)
        assert row[set_count + 2 :] == [""] * (15 * (set_count + 1))
        if set_count:
            assert row[1 : set_count + 2] == ["100.0"] * (set_count + 1)


@pytest.mark.asyncio
async def test_csv_keeps_frozen_counts_after_real_problem_purge(session: AsyncSession, tmp_path: Path) -> None:
    """The actual purge deletes live records while every published CSV value survives."""
    teacher = await _create_user(
        session, name="Teacher", email="teacher-purge-csv@test.example", role=ArenaRole.ARENA_JUDGE
    )
    student = await _make_user(session)
    arena_class = await _make_class(session, teacher)
    await _enroll(session, arena_class, student)
    problem = await _make_problem(session, teacher)
    problem_id = problem.id
    language = await _make_language(session)
    set_id = await _make_set(
        session, teacher, arena_class, name="Frozen", deadline=NOW - timedelta(days=1), problems=[problem]
    )
    for verdict in (Verdict.AC, Verdict.WA, Verdict.WA, Verdict.CE):
        await _submit(session, user=student, problem=problem, language=language, set_id=set_id, verdict=verdict)
    await snapshot_problem_set(session, set_id=set_id, now=NOW)
    await session.commit()
    before = await _download_csv(session, teacher, arena_class.id)

    impact = await lifecycle.inspect_problem_impact(session, problem_id)
    prepared = await lifecycle.prepare_admin_purge(
        session,
        problem_id,
        testcase_dir=tmp_path,
        expected_confirmation_token=impact.confirmation_token,
    )
    await session.commit()
    prepared.quarantine.discard()
    assert await session.get(ArenaProblem, problem_id) is None
    after = await _download_csv(session, teacher, arena_class.id)

    assert after == before
    header, student_row, average_row = list(csv.reader(io.StringIO(after.decode("utf-8-sig"))))
    for row in (student_row, average_row):
        values = dict(zip(header, row, strict=True))
        assert values["[1] Frozen"] == values["Total"] == "100.0"
        assert float(values["Total - Judged"]) == 4
        assert float(values["Total - WA count"]) == 2
        assert values["Total - WA %"] == "50.0"
