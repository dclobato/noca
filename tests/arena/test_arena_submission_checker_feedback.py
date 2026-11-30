#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker diagnostics on the Arena submission detail page (#15).

The submitter and a teacher inspecting the submission read the checker's clean
feedback only. Authority over the problem -- an admin, or a ``can_edit`` user
who owns it -- unlocks every retained attempt and the staff failure summary.
"""

from __future__ import annotations

import signal
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from _tc_helpers import make_arena_test_case
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from shared.db_schema import (
    arena_submission_judgments,
    arena_submission_output_checker_attempts,
    arena_submission_test_results,
    arena_submissions,
)
from shared.db_schema.arena import arena_test_cases
from shared.enumerations import ArenaRole, OutputCheckerFailureReason, ProblemValidatorType
from shared.services.checker_attempt_view import INTERNAL_JUDGING_FAILURE_MESSAGE
from tests.arena.test_arena_teacher_feedback import (
    _build_app,
    _login,
    _make_class,
    _make_language,
    _make_set,
    _make_user,
)
from tests.checker_attempt_seeds import checker_attempt_row

pytestmark = pytest.mark.asyncio

CONTRACT_SUMMARY = "The output checker reported a contract error (exit code 3)."
OUT_SCRIPT = "<script>out()</script>"
ERR_SCRIPT = "<script>err()</script>"


def _assert_both_streams_escaped(text: str) -> None:
    """Both streams render, each as escaped text and never as live markup."""
    for payload in (OUT_SCRIPT, ERR_SCRIPT):
        assert payload not in text
        assert payload.replace("<", "&lt;").replace(">", "&gt;") in text


@dataclass
class _Seeded:
    """The users and ids one scenario needs."""

    submission_id: str
    student: ArenaUser
    teacher: ArenaUser
    author: ArenaUser
    class_id: str
    set_id: str

    def teacher_url(self) -> str:
        """The detail URL through the teacher's validated report context."""
        return (
            f"/submissions/{self.submission_id}?back_class_id={self.class_id}"
            f"&back_set_id={self.set_id}&back_user_id={self.student.id}"
        )


async def _seed(
    session: AsyncSession,
    *,
    results: list[tuple[int, str | None]],
    attempts: list[dict[str, object]],
    program_outputs: dict[int, str] | None = None,
    status: str = "DONE",
    verdict: str | None = "WA",
    held: bool = False,
    error_message: str | None = None,
    teacher_can_edit: bool = False,
    teacher_owns_problem: bool = False,
) -> _Seeded:
    """Seed a class submission to an output-checker problem, with results and attempts.

    Args:
        session: Test database session.
        results: ``(ordinal, verdict)`` of each executed case.
        attempts: Attempt overrides; each needs ``ordinal``.
        program_outputs: Captured contestant stdout by case ordinal.
        status: The judgment's status.
        verdict: Its final verdict.
        held: Hold the judgment for operator repair.
        error_message: The judgment's stored error message.
        teacher_can_edit: Grant the class teacher ``can_edit``.
        teacher_owns_problem: Make the class teacher the problem's owner.

    Returns:
        _Seeded: The scenario.
    """
    teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE, prefix="teacher")
    teacher.can_edit = teacher_can_edit
    student = await _make_user(session, prefix="student")
    author = await _make_user(session, prefix="author")
    language = await _make_language(session)
    problem = ArenaProblem(
        arena_number=int(uuid.uuid4().int % 100_000) + 1,
        title="Rodovia",
        owner_id=teacher.id if teacher_owns_problem else author.id,
        problem_statement="<p>Add a road.</p>",
        enabled=True,
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    session.add(problem)
    await session.flush()
    for ordinal in (1, 2, 3):
        session.add(make_arena_test_case(problem.id, ordinal))
    arena_class = await _make_class(session, teacher)
    problem_set = await _make_set(session, arena_class)
    submission_id = str(uuid.uuid4())
    judgment_id = str(uuid.uuid4())
    await session.execute(
        insert(arena_submissions).values(
            id=submission_id,
            user_id=student.id,
            problem_id=problem.id,
            language_id=language.id,
            source_code="print('x')",
            source_hash="a" * 64,
            source_size_bytes=10,
            problem_set_id=problem_set.id,
        )
    )
    await session.execute(
        insert(arena_submission_judgments).values(
            id=judgment_id,
            submission_id=submission_id,
            status=status,
            final_verdict=verdict,
            autojudge_verdict=verdict,
            error_message=error_message,
            held_at=datetime.now(UTC) if held else None,
            hold_reason="retry_exhausted" if held else None,
        )
    )
    case_ids = dict(
        (
            await session.execute(
                select(arena_test_cases.c.ordinal, arena_test_cases.c.id).where(
                    arena_test_cases.c.problem_id == problem.id
                )
            )
        )
        .tuples()
        .all()
    )
    for ordinal, case_verdict in results:
        await session.execute(
            insert(arena_submission_test_results).values(
                id=str(uuid.uuid4()),
                judgment_id=judgment_id,
                test_case_id=case_ids[ordinal],
                test_case_ordinal=ordinal,
                verdict=case_verdict,
                internal_failure=case_verdict is None,
                stdout_excerpt=(program_outputs or {}).get(ordinal),
            )
        )
    for overrides in attempts:
        values = dict(overrides)
        ordinal = int(values.pop("ordinal"))  # type: ignore[call-overload]
        await session.execute(
            insert(arena_submission_output_checker_attempts).values(
                checker_attempt_row("judgment_id", judgment_id, ordinal=ordinal, **values)  # type: ignore[arg-type]
            )
        )
    await session.commit()
    return _Seeded(submission_id, student, teacher, author, arena_class.id, problem_set.id)


async def _get(session: AsyncSession, user: ArenaUser, path: str) -> Response:
    """GET ``path`` as ``user``."""
    app = _build_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        _login(client, app, user)
        return await client.get(path, follow_redirects=False)


async def _owner_and_teacher_pages(session: AsyncSession, seeded: _Seeded) -> list[Response]:
    """The submitter's page and the inspecting teacher's page."""
    return [
        await _get(session, seeded.student, f"/submissions/{seeded.submission_id}"),
        await _get(session, seeded.teacher, seeded.teacher_url()),
    ]


@pytest.mark.parametrize(
    ("verdict", "results"),
    [("AC", [(1, "AC"), (2, "AC")]), ("WA", [(1, "AC"), (2, "WA")]), ("PE", [(1, "AC"), (2, "PE")])],
)
async def test_the_submitter_and_teacher_read_the_clean_feedback(
    session: AsyncSession, verdict: str, results: list[tuple[int, str | None]]
) -> None:
    """Show clean feedback and the rejected case's escaped program output."""
    seeded = await _seed(
        session,
        verdict=verdict,
        results=results,
        attempts=[{"ordinal": 2, "verdict": verdict, "stdout": "pair 3 4 is fine", "stderr": "debug line"}],
        program_outputs={1: "earlier case output", 2: "<tag>\nsecond line\n"},
    )

    for page in await _owner_and_teacher_pages(session, seeded):
        assert page.status_code == 200, page.text
        assert "Output checker feedback" in page.text
        assert "pair 3 4 is fine" in page.text and "debug line" in page.text
        assert "earlier case output" not in page.text
        assert "<tag>" not in page.text
        if verdict == "AC":
            assert "Program output · Test case" not in page.text
            assert "&lt;tag&gt;" not in page.text
        else:
            assert "Program output · Test case #2" in page.text
            assert "<code>&lt;tag&gt;\nsecond line\n</code>" in page.text
            assert page.text.index("Output checker feedback") < page.text.index("&lt;tag&gt;")
            assert page.text.index("&lt;tag&gt;") < page.text.index("Validation result")
        assert "Output checker diagnostics" not in page.text
        assert "Test case 2 — attempt" not in page.text


async def test_the_checker_panel_shows_when_the_rejected_program_has_empty_output(session: AsyncSession) -> None:
    """An empty capture has a label and a message in both views of the panel."""
    seeded = await _seed(
        session,
        results=[(2, "WA")],
        attempts=[{"ordinal": 2, "verdict": "WA", "stdout": "Expected at least one word"}],
        program_outputs={2: ""},
        teacher_can_edit=True,
        teacher_owns_problem=True,
    )

    submitter_page, manager_page = await _owner_and_teacher_pages(session, seeded)
    assert "Output checker feedback" in submitter_page.text
    assert "Output checker diagnostics" in manager_page.text
    for page in (submitter_page, manager_page):
        assert page.status_code == 200, page.text
        assert "Program output · Test case #2" in page.text
        assert "No standard output was captured." in page.text
        assert "Expected at least one word" in page.text


async def test_a_contract_failure_reads_as_a_generic_failure_without_authority(session: AsyncSession) -> None:
    """The stored staff summary, the streams and the reason stay hidden."""
    seeded = await _seed(
        session,
        status="FAILED",
        verdict=None,
        error_message=CONTRACT_SUMMARY,
        results=[(1, "AC"), (2, None)],
        program_outputs={2: "output on internal failure"},
        attempts=[
            {"ordinal": 2, "reason": OutputCheckerFailureReason.CONTRACT_EXIT, "stdout": "secret", "stderr": "trace"}
        ],
    )

    for page in await _owner_and_teacher_pages(session, seeded):
        assert page.status_code == 200, page.text
        assert INTERNAL_JUDGING_FAILURE_MESSAGE in page.text
        for detail in (
            CONTRACT_SUMMARY,
            "secret",
            "trace",
            "Contract error",
            "Output checker diagnostics",
            "output on internal failure",
        ):
            assert detail not in page.text


@pytest.mark.parametrize(
    "reason",
    [OutputCheckerFailureReason.STAGING, OutputCheckerFailureReason.SIGNAL, OutputCheckerFailureReason.WATCHDOG],
    ids=["staging", "crash", "timeout"],
)
async def test_a_held_checker_failure_shows_no_details_without_authority(
    session: AsyncSession, reason: OutputCheckerFailureReason
) -> None:
    """A held judgment keeps its generic hold notice and leaks nothing about the checker."""
    seeded = await _seed(
        session,
        status="QUEUED",
        verdict=None,
        held=True,
        error_message="Output checker inputs could not be staged: disk full",
        results=[(1, "AC"), (2, None)],
        attempts=[
            {"ordinal": 2, "attempt": 1, "reason": reason, "stdout": "attempt one words"},
            {"ordinal": 2, "attempt": 2, "reason": reason, "stderr": "attempt two words"},
        ],
    )

    for page in await _owner_and_teacher_pages(session, seeded):
        assert page.status_code == 200, page.text
        assert "waiting for administrator repair" in page.text
        for detail in ("attempt one words", "attempt two words", "disk full", "Output checker", "Exit code"):
            assert detail not in page.text


async def test_a_clean_retry_after_a_crash_shows_only_the_retry(session: AsyncSession) -> None:
    """The crashed first attempt's streams never reach a viewer without authority."""
    seeded = await _seed(
        session,
        results=[(1, "WA")],
        attempts=[
            {"ordinal": 1, "attempt": 1, "reason": OutputCheckerFailureReason.SIGNAL, "stdout": "crash words"},
            {"ordinal": 1, "attempt": 2, "verdict": "WA", "stdout": "retry words"},
        ],
    )

    for page in await _owner_and_teacher_pages(session, seeded):
        assert "retry words" in page.text
        assert "crash words" not in page.text


async def test_an_owning_editor_reads_the_internal_details(session: AsyncSession) -> None:
    """A teacher with ``can_edit`` who owns the problem manages it: everything is shown."""
    seeded = await _seed(
        session,
        status="FAILED",
        verdict=None,
        error_message=CONTRACT_SUMMARY,
        teacher_can_edit=True,
        teacher_owns_problem=True,
        results=[(1, None)],
        attempts=[
            {"ordinal": 1, "attempt": 1, "reason": OutputCheckerFailureReason.SIGNAL, "exit_signal": signal.SIGSEGV},
            {"ordinal": 1, "attempt": 2, "reason": OutputCheckerFailureReason.CONTRACT_EXIT, "stderr": "trace"},
        ],
    )

    page = await _get(session, seeded.teacher, seeded.teacher_url())

    assert page.status_code == 200, page.text
    assert "Output checker diagnostics" in page.text
    assert "Test case 1 — attempt 1" in page.text and "Test case 1 — attempt 2" in page.text
    assert "SIGSEGV" in page.text and "Contract error (exit code 3)" in page.text
    assert CONTRACT_SUMMARY in page.text
    assert INTERNAL_JUDGING_FAILURE_MESSAGE not in page.text


async def test_an_editor_of_other_problems_is_masked_like_any_teacher(session: AsyncSession) -> None:
    """``can_edit`` without owning this problem grants nothing here."""
    seeded = await _seed(
        session,
        status="FAILED",
        verdict=None,
        error_message=CONTRACT_SUMMARY,
        teacher_can_edit=True,
        teacher_owns_problem=False,
        results=[(1, None)],
        attempts=[{"ordinal": 1, "reason": OutputCheckerFailureReason.CONTRACT_EXIT, "stdout": "secret"}],
    )

    page = await _get(session, seeded.teacher, seeded.teacher_url())

    assert INTERNAL_JUDGING_FAILURE_MESSAGE in page.text
    assert "Output checker diagnostics" not in page.text and "secret" not in page.text


async def test_an_admin_reads_everything(session: AsyncSession) -> None:
    """Admins manage every problem."""
    seeded = await _seed(
        session,
        status="FAILED",
        verdict=None,
        error_message=CONTRACT_SUMMARY,
        results=[(1, None)],
        attempts=[
            {
                "ordinal": 1,
                "reason": OutputCheckerFailureReason.CONTRACT_EXIT,
                "stdout": OUT_SCRIPT,
                "stderr": ERR_SCRIPT,
            }
        ],
    )
    admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN, prefix="admin")

    page = await _get(session, admin, f"/submissions/{seeded.submission_id}")

    assert page.status_code == 200, page.text
    assert "Output checker diagnostics" in page.text and "Contract error (exit code 3)" in page.text
    assert CONTRACT_SUMMARY in page.text
    _assert_both_streams_escaped(page.text)


async def test_an_unrelated_user_cannot_open_the_page(session: AsyncSession) -> None:
    """The page's own access rule is unchanged: a stranger gets 404."""
    seeded = await _seed(session, results=[(1, "WA")], attempts=[{"ordinal": 1, "stdout": "private"}])
    stranger = await _make_user(session, prefix="stranger")

    page = await _get(session, stranger, f"/submissions/{seeded.submission_id}")

    assert page.status_code == 404
    assert "private" not in page.text


async def test_an_earlier_cases_attempts_are_not_shown_as_feedback(session: AsyncSession) -> None:
    """After a TLE on case 2, case 1's accepted message is not case 2's feedback."""
    seeded = await _seed(
        session,
        verdict="TLE",
        results=[(1, "AC"), (2, "TLE")],
        attempts=[{"ordinal": 1, "verdict": "AC", "stdout": "case one is fine"}],
    )

    for page in await _owner_and_teacher_pages(session, seeded):
        assert "case one is fine" not in page.text


async def test_checker_output_is_escaped_for_the_submitter(session: AsyncSession) -> None:
    """Markup in either stream is shown as text."""
    seeded = await _seed(
        session, results=[(1, "WA")], attempts=[{"ordinal": 1, "stdout": OUT_SCRIPT, "stderr": ERR_SCRIPT}]
    )

    page = await _get(session, seeded.student, f"/submissions/{seeded.submission_id}")

    _assert_both_streams_escaped(page.text)
