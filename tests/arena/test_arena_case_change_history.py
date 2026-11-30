#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Completed Arena judgments keep their per-case history across test-case edits (#14).

Deleting, bulk-replacing or reordering cases used to cascade away a judgment's
per-case results or re-label them with the cases' current ordinals, and the
expected-output diff compared the student's output with whatever ``.out`` was on
disk now. Results now keep their judgment-time ordinal and outlive their case, and
the diff is shown only while the judgment's ``test_data_generation`` still equals
the problem's ``artifact_generation``. Edits go through the same
``apply_case_action`` the editor routes call.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import arena.services.arena_stopping_case_result as stopping_module
from arena.config import settings as arena_settings
from arena.models.arena_problems import ArenaProblem
from arena.services.admin_problem_case_actions import apply_case_action
from arena.services.arena_stopping_case_result import ExpectedOutputGuard, load_stopping_case_result
from arena.services.checker_attempt_context import _stopping_ordinal
from shared.db_schema.arena import (
    arena_problems,
    arena_submission_interactive_attempts,
    arena_submission_output_checker_attempts,
    arena_submission_test_results,
    arena_test_cases,
)
from shared.enumerations import ProblemValidatorType
from shared.services.testcase_files import get_testcase_path
from shared.services.testcase_pending_ops import CaseContent, PendingTestCaseOps, reference_change_content
from tests.arena.test_admin_problem_judgment import _cases, _make_problem
from tests.arena.test_arena_submission_routes import (
    _build_app,
    _login_user,
    _make_arena_user,
    _make_language,
    _make_submission_with_judgment,
)
from tests.checker_attempt_seeds import checker_attempt_row

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _enforce_foreign_keys(engine: AsyncEngine) -> None:
    """Enforce foreign keys as PostgreSQL does, so ``ON DELETE`` rules really run."""

    def _enable(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    event.listen(engine.sync_engine, "connect", _enable)
    await engine.dispose()


async def _problem(session: AsyncSession, owner_id: str, strategy: ProblemValidatorType) -> ArenaProblem:
    problem_id = await _make_problem(session, owner_id, validator_type=strategy, cases=3)
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    return problem


async def _judgment(session: AsyncSession, problem: ArenaProblem, verdict: str) -> tuple[Any, str, str]:
    owner = await _make_arena_user(session, email_prefix=f"history_{uuid.uuid4().hex[:6]}")
    language = await _make_language(session)
    submission_id, judgment_id = await _make_submission_with_judgment(
        session, owner, problem, language, verdict=verdict
    )
    return owner, submission_id, judgment_id


async def _add_result(
    session: AsyncSession, judgment_id: str, case_id: str, ordinal: int, verdict: str, stdout: str = "wrong\n"
) -> None:
    await session.execute(
        insert(arena_submission_test_results).values(
            id=str(uuid.uuid4()),
            judgment_id=judgment_id,
            test_case_id=case_id,
            test_case_ordinal=ordinal,
            verdict=verdict,
            stdout_excerpt=stdout,
        )
    )


async def _edit(session: AsyncSession, problem: ArenaProblem, action: str) -> None:
    """Apply one editor action to ``problem`` through the editor's own service."""
    ids = [case.id for case in await _cases(session, problem.id)]
    reference = None if problem.validator_type is ProblemValidatorType.INTERACTIVE else b"new-out\n"
    ops = {
        "delete": PendingTestCaseOps(removals=frozenset({ids[0]})),
        "bulk": PendingTestCaseOps(bulk_cases=(CaseContent(input_bytes=b"only\n", output_bytes=reference),)),
        "reorder": PendingTestCaseOps(order=(ids[2], ids[1], ids[0])),
        "replace": PendingTestCaseOps(replacements={ids[1]: CaseContent(input_bytes=b"x\n", output_bytes=reference)}),
        # Issue #13: changing only a checker case's reference output.
        "reference": PendingTestCaseOps(replacements={ids[2]: reference_change_content(b"other-ref\n")}),
        "reference-removal": PendingTestCaseOps(replacements={ids[2]: reference_change_content(None)}),
    }[action]
    await apply_case_action(session, problem, ops, testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR)


async def _result_rows(session: AsyncSession, judgment_id: str) -> list[tuple[int, str]]:
    rows = await session.execute(
        select(arena_submission_test_results.c.test_case_ordinal, arena_submission_test_results.c.verdict)
        .where(arena_submission_test_results.c.judgment_id == judgment_id)
        .order_by(arena_submission_test_results.c.test_case_ordinal)
    )
    return [tuple(row) for row in rows]  # type: ignore[misc]


@pytest.mark.parametrize("action", ["delete", "bulk", "reorder", "reference", "reference-removal"])
async def test_a_checker_judgment_keeps_every_executed_case(session: AsyncSession, action: str) -> None:
    author = await _make_arena_user(session, email_prefix="history_author")
    problem = await _problem(session, author.id, ProblemValidatorType.OUTPUT_CHECKER)
    owner, submission_id, judgment_id = await _judgment(session, problem, "WA")
    cases = await _cases(session, problem.id)
    for case, verdict in zip(cases, ("AC", "AC", "WA"), strict=True):
        await _add_result(session, judgment_id, case.id, case.ordinal, verdict)
    await session.execute(
        insert(arena_submission_output_checker_attempts).values(
            checker_attempt_row("judgment_id", judgment_id, ordinal=3, stdout="kept checker words")
        )
    )
    await session.commit()

    await _edit(session, problem, action)

    assert await _result_rows(session, judgment_id) == [(1, "AC"), (2, "AC"), (3, "WA")]
    stopping = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)
    assert stopping is not None and (stopping.test_case_ordinal, stopping.verdict) == (3, "WA")
    # The checker's retained attempt still matches the stopping case, so its feedback shows.
    assert await _stopping_ordinal(session, judgment_id) == (3, False)
    attempts = await session.scalars(
        select(arena_submission_output_checker_attempts.c.test_case_ordinal).where(
            arena_submission_output_checker_attempts.c.judgment_id == judgment_id
        )
    )
    assert list(attempts) == [3]
    app = _build_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        _login_user(client, app, owner)
        page = await client.get(f"/submissions/{submission_id}")
    assert page.status_code == 200
    assert "test case #3" in page.text, "the page labels the case the judgment ran"
    assert "Output checker feedback" in page.text and "kept checker words" in page.text


@pytest.mark.parametrize("action", ["delete", "bulk", "reorder"])
async def test_an_interactive_judgment_keeps_its_attempts(session: AsyncSession, action: str) -> None:
    author = await _make_arena_user(session, email_prefix="history_interactive_author")
    problem = await _problem(session, author.id, ProblemValidatorType.INTERACTIVE)
    owner, submission_id, judgment_id = await _judgment(session, problem, "WA")
    # The worker writes no result row for an interactive judgment: its history is the attempt.
    await session.execute(
        insert(arena_submission_interactive_attempts).values(
            id=str(uuid.uuid4()),
            judgment_id=judgment_id,
            attempt_number=1,
            test_case_ordinal=2,
            contestant_exit_code=0,
            validator_exit_code=1,
            transcript={"lines": [{"dir": "user", "line": "kept-transcript-line"}], "truncated": False},
            contestant_stderr_excerpt="",
            validator_stderr_excerpt="",
            validator_verdict="WA",
        )
    )
    await session.commit()

    await _edit(session, problem, action)

    attempt = (
        await session.execute(
            select(
                arena_submission_interactive_attempts.c.test_case_ordinal,
                arena_submission_interactive_attempts.c.validator_verdict,
            ).where(arena_submission_interactive_attempts.c.judgment_id == judgment_id)
        )
    ).one()
    assert tuple(attempt) == (2, "WA")
    app = _build_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        _login_user(client, app, owner)
        page = await client.get(f"/submissions/{submission_id}")
    assert page.status_code == 200
    assert "kept-transcript-line" in page.text


async def _standard_wa(session: AsyncSession, *, failing: int = 2) -> tuple[ArenaProblem, Any, str, str]:
    """A standard WA whose stopping case is ``failing``; the judgment ran the data still published."""
    author = await _make_arena_user(session, email_prefix=f"diff_author_{uuid.uuid4().hex[:6]}")
    problem = await _problem(session, author.id, ProblemValidatorType.STANDARD)
    owner, submission_id, judgment_id = await _judgment(session, problem, "WA")
    case = (await _cases(session, problem.id))[failing - 1]
    await _add_result(session, judgment_id, case.id, failing, "WA", stdout=f"not out-{failing}\n")
    await session.commit()
    return problem, owner, submission_id, judgment_id


async def test_an_unchanged_problem_keeps_its_diff(session: AsyncSession) -> None:
    problem, _owner, _submission, judgment_id = await _standard_wa(session)

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)

    assert result is not None and result.output_diff is not None and not result.test_data_changed


@pytest.mark.parametrize("action", ["replace", "reorder", "delete"])
async def test_an_edit_after_the_judgment_replaces_the_diff_with_a_note(session: AsyncSession, action: str) -> None:
    problem, owner, submission_id, judgment_id = await _standard_wa(session)

    await _edit(session, problem, action)

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)
    assert result is not None
    assert (result.test_case_ordinal, result.verdict) == (2, "WA"), "the label is the judgment's, not the case's"
    assert result.output_diff is None and result.test_data_changed
    app = _build_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        _login_user(client, app, owner)
        page = await client.get(f"/submissions/{submission_id}")
    assert page.status_code == 200
    assert "data-test-data-changed" in page.text
    assert "Output mismatch on test case #2" in page.text
    assert "Expected output" not in page.text
    assert "not out-2" in page.text, "the student still sees their own output"


async def test_a_publication_without_a_timestamp_change_still_withholds_the_diff(session: AsyncSession) -> None:
    """Provenance, not clocks: only the generation decides, whatever ``updated_at`` says."""
    problem, _owner, _submission, judgment_id = await _standard_wa(session)
    await session.execute(
        update(arena_problems)
        .where(arena_problems.c.id == problem.id)
        .values(artifact_generation=arena_problems.c.artifact_generation + 1)
    )
    await session.commit()

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)

    assert result is not None and result.output_diff is None and result.test_data_changed


async def test_a_judgment_without_provenance_never_shows_a_diff(session: AsyncSession) -> None:
    problem, _owner, _submission, judgment_id = await _standard_wa(session)
    from shared.db_schema.arena import arena_submission_judgments

    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.id == judgment_id)
        .values(test_data_generation=None)
    )
    await session.commit()

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)

    assert result is not None and result.output_diff is None and result.test_data_changed


async def test_a_deleted_sample_case_is_treated_as_secret(session: AsyncSession) -> None:
    problem, _owner, _submission, judgment_id = await _standard_wa(session, failing=1)
    before = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)
    assert before is not None and before.is_sample

    await _edit(session, problem, "delete")

    after = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)
    assert after is not None
    assert (after.test_case_ordinal, after.is_sample, after.test_data_changed) == (1, False, True)


async def test_an_unresolved_publication_withholds_the_diff(session: AsyncSession) -> None:
    """A crashed Save's journal still fences the directory, so no diff is read from it."""
    from shared.services.problem_package.journal import journal_root_for

    problem, _owner, _submission, judgment_id = await _standard_wa(session)
    journal_root = journal_root_for(arena_settings.PROBLEM_TESTCASE_DIR)
    journal_root.mkdir(parents=True, exist_ok=True)
    journal = journal_root / f"{uuid.uuid4().hex}.journal.json"
    # Unreadable as a journal, but it names the problem: the fence fails closed for it.
    journal.write_text(f'{{"problem_id": "{problem.id}"}}', encoding="utf-8")
    try:
        result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)
    finally:
        journal.unlink()

    assert result is not None and result.output_diff is None and result.diff_unavailable


async def test_a_case_gone_or_moved_without_a_generation_bump_withholds_the_diff(session: AsyncSession) -> None:
    """The generation alone is not trusted: the case must still exist at the judged ordinal."""
    problem, _owner, _submission, gone = await _standard_wa(session)
    other, _owner2, _submission2, moved = await _standard_wa(session)
    await session.execute(
        update(arena_submission_test_results)
        .where(arena_submission_test_results.c.judgment_id == gone)
        .values(test_case_id=None)
    )
    moved_case = (await _cases(session, other.id))[1]
    await session.execute(update(arena_test_cases).where(arena_test_cases.c.id == moved_case.id).values(ordinal=9))
    await session.commit()

    for judgment_id, problem_id in ((gone, problem.id), (moved, other.id)):
        result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem_id)
        assert result is not None and result.output_diff is None and result.test_data_changed


async def test_a_missing_expected_output_is_a_failed_read_not_an_empty_answer(session: AsyncSession) -> None:
    problem, owner, submission_id, judgment_id = await _standard_wa(session)
    get_testcase_path(problem.id, 2, "out", arena_settings.PROBLEM_TESTCASE_DIR).unlink()

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)

    assert result is not None and result.output_diff is None and result.diff_unavailable
    app = _build_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        _login_user(client, app, owner)
        page = await client.get(f"/submissions/{submission_id}")
    assert page.status_code == 200
    assert "data-diff-unavailable" in page.text and "data-test-data-changed" not in page.text


async def test_a_valid_empty_expected_output_gets_its_diff(session: AsyncSession) -> None:
    problem, _owner, _submission, judgment_id = await _standard_wa(session)
    get_testcase_path(problem.id, 2, "out", arena_settings.PROBLEM_TESTCASE_DIR).write_bytes(b"")

    result = await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id)

    assert result is not None and result.output_diff is not None and result.diff_withheld is None


async def test_one_guard_checks_the_problem_once_for_every_result(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page rendering several students' results takes the problem lock once."""
    problem, _owner, _submission, first = await _standard_wa(session)
    _owner2, _submission2, second = await _judgment(session, problem, "WA")
    case = (await _cases(session, problem.id))[1]
    await _add_result(session, second, case.id, 2, "WA")
    await session.commit()
    calls: list[str] = []

    async def timed_out(_session: AsyncSession, problem_id: str) -> None:
        calls.append(problem_id)
        return None

    monkeypatch.setattr(stopping_module, "_readable_generation", timed_out)
    guard = ExpectedOutputGuard()
    results = [
        await load_stopping_case_result(session, judgment_id=judgment_id, problem_id=problem.id, guard=guard)
        for judgment_id in (first, second)
    ]

    assert calls == [problem.id]
    assert all(result is not None and result.diff_unavailable for result in results)
