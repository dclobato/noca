#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``load_test_case_snapshot`` against stored rows and files, for both domains."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _autojudge_db_seeds import _make_arena_user
from _testcase_edit_helpers import CaseSet, domain_case_root, publish_cases, write_case_files
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import autojudge.db._problem as problem_module
from arena.models.arena_problems import ArenaProblem, ArenaTestCase
from autojudge.db import open_db
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.testcase_snapshot import TestCaseDataError
from shared.db_schema import problems
from shared.enumerations import ProblemValidatorType
from shared.services.problem_package.journal import JOURNAL_VERSION, journal_root_for
from web.models.contest import Contest
from web.models.problem import Problem, ProblemTestCase

pytestmark = pytest.mark.asyncio

CASES: CaseSet = {1: (b"1\n", b"one\n"), 3: (b"3\n", b"three\n")}


async def _contest_problem(
    session: AsyncSession, contest: Contest, cases: CaseSet, validator_type: ProblemValidatorType
) -> tuple[str, dict[int, str]]:
    problem = Problem(
        contest_id=contest.id, title="Snapshot", ordinal=2, color="#00ff00", validator_type=validator_type
    )
    session.add(problem)
    await session.flush()
    checker = validator_type is ProblemValidatorType.OUTPUT_CHECKER
    rows = [
        ProblemTestCase(
            problem_id=problem.id,
            ordinal=ordinal,
            input_size_bytes=len(data),
            output_size_bytes=None if checker or reference is None else len(reference),
            reference_size_bytes=len(reference) if checker and reference is not None else None,
        )
        for ordinal, (data, reference) in cases.items()
    ]
    session.add_all(rows)
    await session.commit()
    write_case_files(domain_case_root("contest") / problem.id, cases, checker=checker)
    return problem.id, {row.ordinal: row.id for row in rows}


async def _arena_problem(session: AsyncSession, cases: CaseSet) -> tuple[str, dict[int, str]]:
    user = _make_arena_user(session)
    await session.flush()
    problem = ArenaProblem(
        arena_number=9,
        title="Arena Snapshot",
        owner_id=user.id,
        problem_statement="<p>x</p>",
        validator_type=ProblemValidatorType.STANDARD,
    )
    session.add(problem)
    await session.flush()
    rows = [ArenaTestCase(problem_id=problem.id, ordinal=ordinal) for ordinal in cases]
    session.add_all(rows)
    await session.commit()
    write_case_files(domain_case_root("arena") / problem.id, cases)
    return problem.id, {row.ordinal: row.id for row in rows}


async def test_contest_snapshot_reads_rows_and_files_as_one_version(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest
) -> None:
    problem_id, ids = await _contest_problem(session, running_contest, CASES, ProblemValidatorType.STANDARD)

    async with open_db(engine) as db:
        snapshot = await db.load_test_case_snapshot("contest", problem_id)

    assert snapshot.problem_id == problem_id
    assert snapshot.validator_type is ProblemValidatorType.STANDARD
    assert [(c.test_case_id, c.ordinal, c.input_data, c.reference_output) for c in snapshot.cases] == [
        (ids[1], 1, b"1\n", b"one\n"),
        (ids[3], 3, b"3\n", b"three\n"),
    ]


async def test_arena_snapshot_uses_the_arena_root_and_tables(engine: AsyncEngine, session: AsyncSession) -> None:
    problem_id, ids = await _arena_problem(session, CASES)

    async with open_db(engine) as db:
        snapshot = await db.load_test_case_snapshot("arena", problem_id)

    assert [(c.test_case_id, c.ordinal) for c in snapshot.cases] == [(ids[1], 1), (ids[3], 3)]


async def test_checker_snapshot_keeps_absent_and_empty_references_apart(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest
) -> None:
    cases: CaseSet = {1: (b"1\n", None), 2: (b"2\n", b""), 3: (b"3\n", b"\xef\xbb\xbfref")}
    problem_id, _ = await _contest_problem(session, running_contest, cases, ProblemValidatorType.OUTPUT_CHECKER)

    async with open_db(engine) as db:
        snapshot = await db.load_test_case_snapshot("contest", problem_id)

    assert [case.reference_output for case in snapshot.cases] == [None, b"", b"\xef\xbb\xbfref"]


async def test_each_snapshot_reads_the_latest_publication(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest
) -> None:
    """Nothing is cached: an undispatched job sees whatever is published when it starts."""
    problem_id, _ = await _contest_problem(session, running_contest, CASES, ProblemValidatorType.STANDARD)

    async with open_db(engine) as db:
        before = await db.load_test_case_snapshot("contest", problem_id)
        await publish_cases(engine, "contest", problem_id, {1: (b"new\n", b"NEW\n"), 3: CASES[3]})
        after = await db.load_test_case_snapshot("contest", problem_id)

    assert before.cases[0].input_data == b"1\n"
    assert after.cases[0].input_data == b"new\n"
    assert after.artifact_generation == before.artifact_generation + 1


async def test_a_missing_problem_is_test_data_error(engine: AsyncEngine) -> None:
    async with open_db(engine) as db:
        with pytest.raises(TestCaseDataError, match="no longer exists"):
            await db.load_test_case_snapshot("contest", "missing-problem")


async def test_inconsistent_files_raise_test_data_error(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest
) -> None:
    problem_id, _ = await _contest_problem(session, running_contest, CASES, ProblemValidatorType.STANDARD)
    (domain_case_root("contest") / problem_id / "003.out").unlink()

    async with open_db(engine) as db:
        with pytest.raises(TestCaseDataError, match="Missing expected output"):
            await db.load_test_case_snapshot("contest", problem_id)
        # The failed read ended its transaction, so the connection stays usable.
        await db.connection.execute(update(problems).where(problems.c.id == problem_id).values(title="still usable"))
        await db.connection.commit()


def _write_journal(problem_id: str, state: str) -> Path:
    path = journal_root_for(domain_case_root("contest")) / f"{problem_id}-test.journal.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": JOURNAL_VERSION,
                "problem_id": problem_id,
                "domain": "contest",
                "state": state,
                "kind": "edit",
                "expected_generation": 2,
                "entries": [],
            }
        ),
        encoding="utf-8",
    )
    return path


async def test_an_unresolved_journal_is_retried_then_reported_as_unavailable(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id, _ = await _contest_problem(session, running_contest, CASES, ProblemValidatorType.STANDARD)
    journal = _write_journal(problem_id, "promoted")
    monkeypatch.setattr(problem_module, "SNAPSHOT_FENCE_RETRY_SECONDS", 0)
    try:
        async with open_db(engine) as db:
            with pytest.raises(JudgeOperationalError) as raised:
                await db.load_test_case_snapshot("contest", problem_id)
    finally:
        journal.unlink()

    assert raised.value.reason is OperationalFailureReason.ASSET_UNAVAILABLE


async def test_a_journal_resolved_during_the_retries_lets_the_read_through(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem_id, _ = await _contest_problem(session, running_contest, CASES, ProblemValidatorType.STANDARD)
    journal = _write_journal(problem_id, "promoted")
    monkeypatch.setattr(problem_module, "SNAPSHOT_FENCE_RETRY_SECONDS", 0)
    original = problem_module.unresolved_publication
    calls = 0

    def resolve_after_first(root: Path, wanted: str) -> Path | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            journal.unlink()
        return original(root, wanted)

    monkeypatch.setattr(problem_module, "unresolved_publication", resolve_after_first)

    async with open_db(engine) as db:
        snapshot = await db.load_test_case_snapshot("contest", problem_id)

    assert calls == 2
    assert [case.ordinal for case in snapshot.cases] == [1, 3]


async def test_a_committed_journal_does_not_fence(
    engine: AsyncEngine, session: AsyncSession, running_contest: Contest
) -> None:
    problem_id, _ = await _contest_problem(session, running_contest, CASES, ProblemValidatorType.STANDARD)
    journal = _write_journal(problem_id, "committed")
    try:
        async with open_db(engine) as db:
            snapshot = await db.load_test_case_snapshot("contest", problem_id)
    finally:
        journal.unlink()

    assert len(snapshot.cases) == 2
