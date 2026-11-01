#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Administrative record completeness, contest isolation, and judging provenance."""

from datetime import timedelta

import pytest
from sqlalchemy import event, insert, update
from sqlalchemy.ext.asyncio import AsyncSession

from renderer.page import build_page
from shared.enumerations import JudgmentStatus, Verdict
from tests.web.test_contest_report_query_service import _add_judgment, _add_submission, _make_language
from web.models.clarification import Clarification
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.submission import HumanSubmissionConfirmation, SubmissionJudgment, VerdictOverride
from web.models.users import User
from web.services.contest_records_pdf_service import build_contest_records_spec


@pytest.mark.asyncio
async def test_clarifications_include_private_hidden_unanswered_and_announcements(
    session: AsyncSession, running_contest: Contest, stopped_contest: Contest, team_user: User, judge_user: User
) -> None:
    other = User(
        contest_id=stopped_contest.id,
        username="other-team",
        fullname="Other team",
        role=team_user.role,
        created_by_uberadmin_id=team_user.created_by_uberadmin_id,
        password_hash=team_user.password_hash,
    )
    session.add(other)
    await session.flush()
    records = [
        Clarification(
            team_id=team_user.id,
            question="Private <script>question</script>\nSecond line",
            answer="Answer <b>verbatim</b>",
            judge_id=judge_user.id,
            hidden=True,
            is_contest_public=False,
            created_timestamp_seconds=61,
            answered_timestamp_seconds=92,
        ),
        Clarification(team_id=team_user.id, question="Unanswered", created_timestamp_seconds=180),
        Clarification(
            team_id=judge_user.id,
            judge_id=judge_user.id,
            question="Announcement",
            answer="Public announcement",
            is_announcement=True,
            is_contest_public=True,
            created_timestamp_seconds=120,
        ),
        Clarification(team_id=other.id, question="Another contest secret", created_timestamp_seconds=30),
    ]
    session.add_all(records)
    await session.flush()
    spec = await build_contest_records_spec(session, running_contest, "clarifications", brand_name="NOCA")
    rows = spec.data["rows"]
    assert [row["time"] for row in rows] == ["00:01:01", "00:02:00", "00:03:00"]
    assert rows[0]["answered_time"] == "00:01:32"
    assert rows[0]["minutes"] == rows[0]["answered_minutes"] == 1
    assert [row["minutes"] for row in rows] == [1, 2, 3]
    assert rows[0]["hidden"] and not rows[0]["public"]
    assert rows[0]["author"] == "Team A (team_a)"
    assert rows[0]["answered_by"] == "Judge X (judge_x)"
    assert rows[1]["announcement"] and rows[1]["author"] == "Judge X (judge_x)"
    html = build_page(spec)
    assert "Another contest secret" not in html
    assert "&lt;script&gt;question&lt;/script&gt;" in html
    assert "&lt;b&gt;verbatim&lt;/b&gt;" in html
    assert "No answer recorded" in html and "Hidden" in html
    assert "Generated" in html and "UTC" in html
    assert (
        spec.render_hash
        == (await build_contest_records_spec(session, running_contest, "clarifications", brand_name="NOCA")).render_hash
    )
    records[0].answer = "Edited reply"
    await session.flush()
    assert (
        spec.render_hash
        != (await build_contest_records_spec(session, running_contest, "clarifications", brand_name="NOCA")).render_hash
    )


@pytest.mark.asyncio
async def test_submission_snapshot_uses_active_judgment_and_current_override_without_source_code(
    session: AsyncSession,
    running_contest: Contest,
    stopped_contest: Contest,
    team_user: User,
    judge_user: User,
    another_judge_user: User,
    contest_problem: Problem,
) -> None:
    running_contest.autojudge_only = False
    language = await _make_language(session)
    first = await _add_submission(session, problem=contest_problem, team=team_user, language=language, seconds=61)
    await _add_judgment(session, first, status=JudgmentStatus.SUPERSEDED, verdict=None, offset_seconds=1)
    active = await _add_judgment(session, first, status=JudgmentStatus.DONE, verdict=Verdict.AC, offset_seconds=2)
    await _add_judgment(session, first, status=JudgmentStatus.FAILED, verdict=None, offset_seconds=3)
    for index, judge in enumerate((judge_user, another_judge_user)):
        await session.execute(
            insert(HumanSubmissionConfirmation.__table__).values(
                judgment_id=active.id,
                judge_id=judge.id,
                confirmed_verdict=Verdict.AC,
                is_chief_confirmation=False,
                created_at=active.created_at + timedelta(seconds=index + 1),
            )
        )
    await session.execute(
        insert(VerdictOverride.__table__).values(
            submission_id=first.id,
            judgment_id=active.id,
            overridden_by=judge_user.id,
            original_verdict=Verdict.AC,
            new_verdict=Verdict.WA,
            reason="Override",
            created_at=active.created_at + timedelta(seconds=10),
        )
    )
    await session.execute(
        update(SubmissionJudgment).where(SubmissionJudgment.id == active.id).values(final_verdict=Verdict.WA)
    )
    second = await _add_submission(session, problem=contest_problem, team=team_user, language=language, seconds=120)
    await _add_judgment(session, second, status=JudgmentStatus.DONE, verdict=Verdict.AC, offset_seconds=1)
    await _add_judgment(session, second, status=JudgmentStatus.QUEUED, verdict=None, offset_seconds=2)
    # Another contest's problem must never enter the report.
    other_problem = Problem(
        contest_id=stopped_contest.id,
        ordinal=1,
        title="Other contest",
        color="#000000",
        validator_type=contest_problem.validator_type,
    )
    other_team = User(
        contest_id=stopped_contest.id,
        username="other-team",
        fullname="Other team",
        role=team_user.role,
        created_by_uberadmin_id=team_user.created_by_uberadmin_id,
        password_hash=team_user.password_hash,
    )
    unsubmitted_problem = Problem(
        contest_id=running_contest.id,
        ordinal=2,
        title="Unsubmitted <problem>",
        color="#111111",
        validator_type=contest_problem.validator_type,
    )
    session.add_all([other_problem, other_team, unsubmitted_problem])
    await session.flush()
    await _add_submission(session, problem=other_problem, team=other_team, language=language, seconds=170)
    await session.commit()
    session.expunge_all()
    statements: list[str] = []
    connection = await session.connection()

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        spec = await build_contest_records_spec(
            session, running_contest, "submissions", brand_name="NOCA", base_url="https://contest.test/prefix/"
        )
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", capture)
    assert all("source_code" not in statement for statement in statements)
    rows = spec.data["rows"]
    assert len(rows) == 2
    assert rows[0]["minutes"] == 1 and rows[0]["problem"] == "A"
    assert rows[0]["url"] == f"https://contest.test/prefix/c/{running_contest.login_slug}/submissions/{first.id}/review"
    assert spec.data["problems"] == [
        {"letter": "A", "title": contest_problem.title},
        {"letter": "B", "title": "Unsubmitted <problem>"},
    ]
    assert rows[0]["time"] == "00:01:01" and rows[0]["language"] == "Python - N/A"
    assert rows[0]["autojudge"] == "AC" and rows[0]["final"] == "WA"
    assert rows[0]["judge1"] == "AC"
    assert rows[0]["judge2"] == "AC"
    assert rows[0]["chief"] == "WA"
    assert rows[0]["human_decisions"] == [
        {"stage": "Judge 1", "verdict": "AC", "author": "Judge X (judge_x)"},
        {"stage": "Judge 2", "verdict": "AC", "author": "Judge Y (judge_y)"},
        {"stage": "Chief judge (override)", "verdict": "WA", "author": "Judge X (judge_x)"},
    ]
    assert rows[1]["autojudge"] == rows[1]["final"] == rows[1]["judge1"] == "Pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["clarifications", "submissions"])
async def test_empty_contest_produces_an_explicit_empty_report(
    session: AsyncSession, running_contest: Contest, kind
) -> None:
    spec = await build_contest_records_spec(session, running_contest, kind, brand_name="NOCA")
    assert spec.data["rows"] == []
    assert "No " in build_page(spec)


@pytest.mark.asyncio
async def test_autojudge_only_reports_human_stages_as_not_applicable(
    session: AsyncSession, running_contest: Contest, team_user: User, contest_problem: Problem
) -> None:
    running_contest.autojudge_only = True
    language = await _make_language(session)
    submission = await _add_submission(session, problem=contest_problem, team=team_user, language=language, seconds=1)
    await _add_judgment(session, submission, status=JudgmentStatus.DONE, verdict=Verdict.AC, offset_seconds=1)
    spec = await build_contest_records_spec(session, running_contest, "submissions", brand_name="NOCA")
    row = spec.data["rows"][0]
    assert row["judge1"] == row["judge2"] == row["chief"] == "N/A"


@pytest.mark.asyncio
async def test_chief_confirmation_keeps_its_verdict_and_identity(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User, contest_problem: Problem
) -> None:
    running_contest.autojudge_only = False
    language = await _make_language(session)
    submission = await _add_submission(session, problem=contest_problem, team=team_user, language=language, seconds=1)
    judgment = await _add_judgment(
        session, submission, status=JudgmentStatus.DONE, verdict=Verdict.AC, offset_seconds=1
    )
    await session.execute(
        insert(HumanSubmissionConfirmation.__table__).values(
            judgment_id=judgment.id,
            judge_id=judge_user.id,
            confirmed_verdict=Verdict.WA,
            is_chief_confirmation=True,
        )
    )
    await session.execute(
        update(SubmissionJudgment).where(SubmissionJudgment.id == judgment.id).values(final_verdict=Verdict.WA)
    )
    spec = await build_contest_records_spec(session, running_contest, "submissions", brand_name="NOCA")
    row = spec.data["rows"][0]
    assert row["chief"] == "WA"
    assert row["human_decisions"] == [{"stage": "Chief judge", "verdict": "WA", "author": "Judge X (judge_x)"}]
    assert row["final"] == "WA" and row["autojudge"] == "AC"
