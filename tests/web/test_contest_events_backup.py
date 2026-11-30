#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest events in backup archives: released v9 shape, v10 round trip, legacy restore (#391)."""

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import (
    contest_events,
    judging_fixes,
    problem_custom_validators,
    problems,
    submission_judgment_audit,
    submission_judgments,
    submission_test_results,
    tasks,
)
from shared.enumerations import CustomValidatorCandidateState, TaskType
from tests.web.test_contest_backup_service import _export, _restore, _seed_contest
from web.models import Contest, ContestEvent, Submission, SubmissionJudgment, SubmissionJudgmentAudit, UberAdmin
from web.services.contest_backup_service import ContestBackupError
from web.services.contest_backup_service import models as backup_models


async def _seed_with_event(session: AsyncSession, uberadmin: UberAdmin) -> Contest:
    contest = await _seed_contest(session, uberadmin)
    await session.execute(
        insert(contest_events).values(
            id="ev-1",
            contest_id=contest.id,
            kind="REJUDGE",
            timestamp_seconds=60,
            actor_uberadmin_id=uberadmin.id,
            actor_label="UA — UberAdmin",
            visibility="public",
            reason_category="other",
            reason="Team asked",
            submission_id="sub-1",
            payload={"public": {"submission_count": 1}, "staff": {"from_status": "DONE", "recovery": False}},
        )
    )
    await session.execute(update(submission_judgment_audit).values(contest_event_id="ev-1"))
    await session.execute(update(problems).where(problems.c.contest_id == contest.id).values(artifact_generation=12))
    await session.execute(update(submission_judgments).values(test_data_generation=7))
    await session.commit()
    return contest


def _members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {info.filename: archive.read(info.filename) for info in archive.infolist()}


def _rewrite(source: Path, target: Path, edit) -> Path:  # type: ignore[no-untyped-def]
    members = _members(source)
    edit(members)
    with zipfile.ZipFile(target, "w") as output:
        for name, data in members.items():
            output.writestr(name, data)
    return target


@pytest.fixture
def v9(monkeypatch: pytest.MonkeyPatch) -> None:
    """Produce legacy archives with the previous writer's layout."""
    monkeypatch.setattr(backup_models, "FORMAT_VERSION", 9)


async def test_v9_export_keeps_the_released_shape(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, v9: None
) -> None:
    contest = await _seed_with_event(session, uberadmin)
    members = _members(await _export(session, contest, tmp_path))
    assert json.loads(members["manifest.json"])["format_version"] == 9
    assert "contest_events.json" not in members
    assert b"contest_event_id" not in members["judgments.json"]
    assert b"test_data_generation" not in members["judgments.json"]
    assert b"retrieval_delivery_id" not in members["tasks.json"]


async def _seed_v10_only_state(session: AsyncSession, variant: str) -> None:
    """Store a row shape the released backup format cannot represent."""
    if variant == "revocation":
        await session.execute(update(tasks).values(type=TaskType.REVOKE_BALLOON))
    elif variant == "withdrawn":
        await session.execute(update(tasks).values(balloon_revoked=True))
    elif variant == "validated":
        await session.execute(
            update(problem_custom_validators).values(
                candidate_state=CustomValidatorCandidateState.VALIDATED,
                candidate_token="compiled-token",
                candidate_source="print(2)",
                candidate_language_id=problem_custom_validators.c.active_language_id,
                candidate_validated_at=datetime.now(UTC),
            )
        )
    elif variant == "detached":
        await session.execute(update(submission_test_results).values(test_case_id=None))
    else:
        problem_id = await session.scalar(select(problems.c.id))
        await session.execute(insert(judging_fixes).values(event_id="ev-1", problem_id=problem_id, generation=12))
    await session.commit()


@pytest.mark.parametrize("variant", ["fix", "revocation", "withdrawn", "validated", "detached"])
async def test_v9_export_refuses_judging_data_it_cannot_preserve(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, variant: str, v9: None
) -> None:
    """Reject an export before it can silently drop newer judging data."""
    contest = await _seed_with_event(session, uberadmin)
    await _seed_v10_only_state(session, variant)
    with pytest.raises(ContestBackupError, match="backup format 10"):
        await _export(session, contest, tmp_path)


async def test_v9_restore_rejects_unexpected_fix_state(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, v9: None
) -> None:
    """A legacy manifest cannot conceal judging-fix state."""
    contest = await _seed_with_event(session, uberadmin)
    archive = await _export(session, contest, tmp_path)
    tampered = _rewrite(
        archive, tmp_path / "unexpected-fixes.zip", lambda members: members.update({"judging_fixes.json": b"[]"})
    )
    with pytest.raises(ContestBackupError, match="judging_fixes.json requires contest backup format 10"):
        await _restore(session, tampered, uberadmin)


async def test_legacy_archive_restores_without_events(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, v9: None
) -> None:
    contest = await _seed_with_event(session, uberadmin)
    restored = await _restore(session, await _export(session, contest, tmp_path), uberadmin)
    events = (await session.scalars(select(ContestEvent).where(ContestEvent.contest_id == restored.id))).all()
    assert events == []
    generations = list(
        await session.scalars(
            select(SubmissionJudgment.test_data_generation)
            .join(Submission)
            .join(problems, problems.c.id == Submission.problem_id)
            .where(problems.c.contest_id == restored.id)
        )
    )
    assert generations and set(generations) == {12}


async def test_v10_round_trip_remaps_events_and_links(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_with_event(session, uberadmin)
    archive = await _export(session, contest, tmp_path)
    assert json.loads(_members(archive)["manifest.json"])["format_version"] == 10
    restored = await _restore(session, archive, uberadmin)
    (event,) = (await session.scalars(select(ContestEvent).where(ContestEvent.contest_id == restored.id))).all()
    assert event.id != "ev-1" and event.actor_uberadmin_id is None and event.actor_label == "UA — UberAdmin"
    assert event.submission_id not in (None, "sub-1") and event.reason == "Team asked"
    linked = (
        await session.scalars(
            select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.contest_event_id == event.id)
        )
    ).all()
    assert linked and all(row.submission_id == event.submission_id for row in linked)
    generations = list(
        await session.scalars(
            select(SubmissionJudgment.test_data_generation).where(
                SubmissionJudgment.submission_id == event.submission_id
            )
        )
    )
    assert generations and set(generations) == {7}


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda m: m.pop("contest_events.json"), "missing contest_events.json"),
        (
            lambda m: m.__setitem__(
                "contest_events.json",
                json.dumps([{**json.loads(m["contest_events.json"])[0], "kind": "VERDICT_OVERRIDE"}]).encode(),
            ),
            "cannot be stored as public",
        ),
        (
            lambda m: m.__setitem__(
                "contest_events.json",
                json.dumps([{**json.loads(m["contest_events.json"])[0], "contest_id": "elsewhere"}]).encode(),
            ),
            "different contest",
        ),
    ],
)
async def test_v10_archive_violations_are_refused(
    session: AsyncSession,
    uberadmin: UberAdmin,
    tmp_path: Path,
    edit,
    message: str,  # type: ignore[no-untyped-def]
) -> None:
    contest = await _seed_with_event(session, uberadmin)
    broken = _rewrite(await _export(session, contest, tmp_path), tmp_path / "broken.zip", edit)
    with pytest.raises(ContestBackupError, match=message):
        await _restore(session, broken, uberadmin)


async def test_pending_fix_round_trip_remaps_membership_and_baseline(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """A restored pending fix keeps its distinct start, work and pre-fix team baseline."""
    from shared.contest_events import ContestEventReasonCategory
    from shared.db_schema import judging_fix_accepted_teams
    from shared.services.problem_editor_save import lock_problem_row
    from web.models import Problem, Submission
    from web.services.judging_service.problem_fix import queue_problem_fix

    contest = await _seed_with_event(session, uberadmin)
    problem = await session.scalar(select(Problem).where(Problem.contest_id == contest.id))
    assert problem is not None
    assert await lock_problem_row(session, "contest", problem.id)
    await queue_problem_fix(
        session,
        contest,
        problem,
        generation=problem.artifact_generation,
        actor=uberadmin,
        confirmed_count=1,
        reason_category=ContestEventReasonCategory.TEST_CASES,
        reason="Fix one expected output",
        now=datetime.now(UTC),
    )
    await session.commit()
    for variant in ("revocation", "validated", "detached"):
        await _seed_v10_only_state(session, variant)

    archive = await _export(session, contest, tmp_path)
    restored = await _restore(session, archive, uberadmin)
    (pending,) = (
        await session.execute(
            select(judging_fixes)
            .join(Problem, Problem.id == judging_fixes.c.problem_id)
            .where(Problem.contest_id == restored.id)
        )
    ).all()
    assert pending.problem_id != problem.id
    assert pending.generation == problem.artifact_generation
    restored_problem = await session.get(Problem, pending.problem_id)
    assert restored_problem is not None
    validator = (
        await session.execute(
            select(problem_custom_validators).where(problem_custom_validators.c.problem_id == pending.problem_id)
        )
    ).one()
    assert validator.candidate_state == CustomValidatorCandidateState.VALIDATED
    assert validator.candidate_token and validator.candidate_token != "compiled-token"
    assert validator.candidate_source == "print(2)"
    assert (
        await session.scalar(select(tasks.c.type).where(tasks.c.problem_id == pending.problem_id))
        == TaskType.REVOKE_BALLOON
    )
    restored_result = (
        await session.execute(
            select(submission_test_results.c.test_case_id, submission_test_results.c.test_case_ordinal)
            .join(submission_judgments, submission_judgments.c.id == submission_test_results.c.judgment_id)
            .join(Submission, Submission.id == submission_judgments.c.submission_id)
            .where(Submission.problem_id == pending.problem_id)
        )
    ).one()
    assert restored_result == (None, 1)
    restored_team = await session.scalar(select(Submission.team_id).where(Submission.problem_id == pending.problem_id))
    assert restored_team is not None
    assert (
        await session.scalar(
            select(judging_fix_accepted_teams.c.team_id).where(
                judging_fix_accepted_teams.c.event_id == pending.event_id
            )
        )
        == restored_team
    )


async def test_v10_round_trips_a_pending_rejudge_and_its_system_notice(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restorable notice retains its event and problem ownership under new IDs."""
    from shared.db_schema import pending_rejudges
    from web.models import Clarification, Problem
    from web.services.judging_service import rejudge_submission

    contest = await _seed_contest(session, uberadmin)
    await rejudge_submission(
        session,
        "sub-1",
        uberadmin,
        contest,
        reason="The reviewer requested another judgment.",
        expected_judgment_id="judg-new",
    )
    await session.commit()
    with monkeypatch.context() as legacy:
        legacy.setattr(backup_models, "FORMAT_VERSION", 9)
        with pytest.raises(ContestBackupError, match="System announcements"):
            await _export(session, contest, tmp_path)
    archive = await _export(session, contest, tmp_path)
    members = _members(archive)
    (pending,) = json.loads(members["pending_rejudges.json"])
    (source_event,) = [row for row in json.loads(members["contest_events.json"]) if row["kind"] == "REJUDGE"]
    assert source_event["clarification_id"]
    assert pending["event_id"] == source_event["id"]

    def remove_pending(entries: dict[str, bytes]) -> None:
        entries["pending_rejudges.json"] = b"[]"

    broken = _rewrite(archive, tmp_path / "missing-rejudge-work.zip", remove_pending)
    with pytest.raises(ContestBackupError, match="Pending rejudge state"):
        await _restore(session, broken, uberadmin)

    restored = await _restore(session, archive, uberadmin)
    event = await session.scalar(
        select(ContestEvent).where(ContestEvent.contest_id == restored.id, ContestEvent.kind == "REJUDGE")
    )
    assert event is not None and event.id != source_event["id"]
    problem = await session.scalar(select(Problem).where(Problem.contest_id == restored.id))
    assert problem is not None and problem.id != pending["problem_id"]
    notice = await session.get(Clarification, event.clarification_id)
    assert notice is not None and notice.id != source_event["clarification_id"]
    assert notice.team_id is None and notice.problem_id == problem.id
    assert (
        await session.scalar(select(pending_rejudges.c.event_id).where(pending_rejudges.c.problem_id == problem.id))
        == event.id
    )


async def test_v10_round_trips_balloon_type_and_acquisition_history(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """Preserve the exact delivery referenced by a retrieval and its staff event."""
    from web.services.contest_event_service.report import summarize

    contest = await _seed_with_event(session, uberadmin)
    delivery = (await session.execute(select(tasks).where(tasks.c.id == "tk-1"))).mappings().one()
    now = datetime.now(UTC)
    await session.execute(
        update(tasks).where(tasks.c.id == "tk-1").values(type=TaskType.FIRST_BALLOON, balloon_revoked=True)
    )
    await session.execute(
        insert(tasks).values(
            **dict(
                delivery,
                id="retrieval",
                type=TaskType.REVOKE_BALLOON,
                acquired_at=now,
                acquired_timestamp_seconds=81,
                balloon_revoked=False,
                retrieval_delivery_id="tk-1",
            )
        )
    )
    await session.execute(
        insert(contest_events).values(
            id="balloon-event",
            contest_id=contest.id,
            kind="BALLOON_REVOKED",
            visibility="staff",
            actor_label="System",
            timestamp_seconds=80,
            task_id="retrieval",
            problem_id=delivery["problem_id"],
            team_id=delivery["team_id"],
            payload={"public": {}, "staff": {"task": {"task_type": "REVOKE_BALLOON", "balloon_type": "FIRST_BALLOON"}}},
        )
    )
    await session.commit()
    restored = await _restore(session, await _export(session, contest, tmp_path), uberadmin)
    event = await session.scalar(
        select(ContestEvent).where(ContestEvent.contest_id == restored.id, ContestEvent.kind == "BALLOON_REVOKED")
    )
    assert event is not None and event.task_id not in (None, "retrieval")
    retrieved = (await session.execute(select(tasks).where(tasks.c.id == event.task_id))).mappings().one()
    assert retrieved["acquired_timestamp_seconds"] == 81
    assert retrieved["acquired_at"] is not None and retrieved["finished_at"] is None
    assert retrieved["retrieval_delivery_id"] not in (None, "tk-1")
    original = (
        (await session.execute(select(tasks).where(tasks.c.id == retrieved["retrieval_delivery_id"]))).mappings().one()
    )
    assert original["team_id"] == retrieved["team_id"] and original["type"] == TaskType.FIRST_BALLOON
    assert summarize(event.kind, event.payload) == "Retrieve first-solve balloon (star)"
