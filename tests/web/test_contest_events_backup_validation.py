#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validation and remapping of contest events in v10 backups (#391, review findings C8, C9, C13)."""

import json
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import contest_events, submission_judgment_audit, verdict_overrides
from tests.web.test_contest_backup_service import _export, _restore, _seed_contest
from tests.web.test_contest_events_backup import _rewrite, _seed_with_event, v10  # noqa: F401  (fixture)
from web.models import ContestEvent, Problem, SubmissionJudgmentAudit, UberAdmin, VerdictOverride
from web.services.contest_backup_service import ContestBackupError

# Every test here simulates the v10 release, which activates the event member and links.
pytestmark = pytest.mark.usefixtures("v10")


def _edit_events(edit):  # type: ignore[no-untyped-def]
    """Return an archive editor applying ``edit(events, members)`` to contest_events.json."""

    def apply(members: dict[str, bytes]) -> None:
        events = json.loads(members["contest_events.json"])
        edit(events, members)
        members["contest_events.json"] = json.dumps(events).encode()

    return apply


async def test_c8_restore_writes_the_validated_payload(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """A coercible value is restored in its validated form, not as the raw archive text."""
    contest = await _seed_with_event(session, uberadmin)

    def edit(events, members):  # type: ignore[no-untyped-def]
        events[0]["payload"]["staff"]["recovery"] = "false"

    archive = _rewrite(await _export(session, contest, tmp_path), tmp_path / "coerced.zip", _edit_events(edit))
    restored = await _restore(session, archive, uberadmin)
    (event,) = (await session.scalars(select(ContestEvent).where(ContestEvent.contest_id == restored.id))).all()
    assert event.payload["staff"]["recovery"] is False


async def test_c9_event_team_must_be_its_submissions_team(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_with_event(session, uberadmin)

    def edit(events, members):  # type: ignore[no-untyped-def]
        users = json.loads(members["users.json"])
        events[0]["team_id"] = next(user["id"] for user in users if user["role"] != "TEAM")

    archive = _rewrite(await _export(session, contest, tmp_path), tmp_path / "team.zip", _edit_events(edit))
    with pytest.raises(ContestBackupError, match="other than its submission"):
        await _restore(session, archive, uberadmin)


async def test_c9_an_explicit_audit_cannot_link_to_an_override_event(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_with_event(session, uberadmin)

    def edit(events, members):  # type: ignore[no-untyped-def]
        events[0].update(
            kind="VERDICT_OVERRIDE",
            visibility="staff",
            reason_category=None,
            payload={"public": {}, "staff": {"original_verdict": "WA", "new_verdict": "AC"}},
        )
        judgments = json.loads(members["judgments.json"])
        for entry in judgments:
            for row in entry["audit"]:
                row["event_source"] = "WEB"
        members["judgments.json"] = json.dumps(judgments).encode()

    archive = _rewrite(await _export(session, contest, tmp_path), tmp_path / "override.zip", _edit_events(edit))
    with pytest.raises(ContestBackupError, match="Only a model-hook"):
        await _restore(session, archive, uberadmin)


async def test_c13_round_trip_keeps_consequences_and_remaps_recovery_problems(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_with_event(session, uberadmin)
    problem_id = (await session.scalars(select(Problem.id).where(Problem.contest_id == contest.id))).one()
    for values in (
        {
            "id": "ev-consequence",
            "kind": "OVERRIDE_SUPERSEDED",
            "visibility": "staff",
            "submission_id": "sub-1",
            "caused_by_event_id": "ev-1",
            "payload": {"public": {}, "staff": {"original_verdict": "WA", "new_verdict": "AC"}},
        },
        {
            "id": "ev-recovery",
            "kind": "REJUDGE_RECOVERY_BATCH",
            "visibility": "public",
            "payload": {
                "public": {"problems": [{"letter": "A", "title": "P"}], "recovered_count": 1},
                "staff": {"batch_id": "source-batch", "problem_ids": [problem_id], "skipped_count": 0},
            },
        },
    ):
        await session.execute(
            insert(contest_events).values(contest_id=contest.id, timestamp_seconds=120, actor_label="System", **values)
        )
    await session.commit()
    restored = await _restore(session, await _export(session, contest, tmp_path), uberadmin)
    events = {
        event.kind: event
        for event in (await session.scalars(select(ContestEvent).where(ContestEvent.contest_id == restored.id))).all()
    }
    new_problem = (await session.scalars(select(Problem.id).where(Problem.contest_id == restored.id))).one()
    assert events["OVERRIDE_SUPERSEDED"].caused_by_event_id == events["REJUDGE"].id
    assert events["REJUDGE_RECOVERY_BATCH"].payload["staff"]["problem_ids"] == [new_problem]
    assert events["REJUDGE_RECOVERY_BATCH"].payload["staff"]["batch_id"] is None


async def test_c13_v10_archive_without_the_link_column_is_refused(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_with_event(session, uberadmin)

    def strip(members: dict[str, bytes]) -> None:
        judgments = json.loads(members["judgments.json"])
        for entry in judgments:
            for row in entry["audit"]:
                row.pop("contest_event_id", None)
        members["judgments.json"] = json.dumps(judgments).encode()

    archive = _rewrite(await _export(session, contest, tmp_path), tmp_path / "nolink.zip", strip)
    with pytest.raises(ContestBackupError, match="missing columns"):
        await _restore(session, archive, uberadmin)


async def test_c13_valid_override_links_survive_the_round_trip(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """The override row and the model-hook audit it induced keep pointing at the restored override event."""
    contest = await _seed_contest(session, uberadmin)
    await session.execute(
        insert(contest_events).values(
            id="ev-override",
            contest_id=contest.id,
            kind="VERDICT_OVERRIDE",
            timestamp_seconds=43,
            actor_label="Admin",
            visibility="staff",
            submission_id="sub-1",
            payload={"public": {}, "staff": {"original_verdict": "WA", "new_verdict": "AC"}},
        )
    )
    await session.execute(
        update(verdict_overrides).where(verdict_overrides.c.id == "ov-1").values(contest_event_id="ev-override")
    )
    await session.execute(
        update(submission_judgment_audit)
        .where(submission_judgment_audit.c.id == "au-1")
        .values(contest_event_id="ev-override")
    )
    await session.commit()
    restored = await _restore(session, await _export(session, contest, tmp_path), uberadmin)
    (event,) = (await session.scalars(select(ContestEvent).where(ContestEvent.contest_id == restored.id))).all()
    override = (
        await session.scalars(select(VerdictOverride).where(VerdictOverride.submission_id == event.submission_id))
    ).one()
    audit_links = (
        await session.scalars(
            select(SubmissionJudgmentAudit.contest_event_id).where(
                SubmissionJudgmentAudit.submission_id == event.submission_id,
                SubmissionJudgmentAudit.contest_event_id.is_not(None),
            )
        )
    ).all()
    assert event.kind == "VERDICT_OVERRIDE" and event.id != "ev-override"
    assert override.contest_event_id == event.id
    assert audit_links == [event.id]
