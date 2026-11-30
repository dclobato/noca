#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Portable rejudge links, external identities and legacy backup compatibility."""

import json
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import submission_judgment_audit as audits
from tests.web.test_contest_backup_service import _export, _restore, _seed_contest
from web.models import Contest, SubmissionJudgment, SubmissionJudgmentAudit, UberAdmin
from web.services.contest_backup_service import ContestBackupError
from web.services.contest_backup_service import models as backup_models
from web.services.contest_backup_service.audit_validation import REJUDGE_AUDIT_COLUMNS


def _rewrite(source: Path, target: Path, version: int, *, drop: bool = True, reverse: bool = False) -> Path:
    """Adjust the actual archive to an older schema or reversed judgment order."""
    with zipfile.ZipFile(source) as archive, zipfile.ZipFile(target, "w") as output:
        for info in archive.infolist():
            data = archive.read(info.filename)
            if info.filename == "manifest.json":
                manifest = json.loads(data)
                manifest["format_version"] = version
                data = json.dumps(manifest).encode()
            elif info.filename == "judgments.json":
                entries = json.loads(data)
                if drop:
                    for entry in entries:
                        for row in entry["audit"]:
                            for column in REJUDGE_AUDIT_COLUMNS:
                                row.pop(column, None)
                if reverse:
                    entries.reverse()
                data = json.dumps(entries).encode()
            output.writestr(info.filename, data)
    return target


@pytest.mark.parametrize("version", [7, 8])
async def test_legacy_archives_without_new_columns_restore(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, version: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old audit metadata remains unknown, without fabricating historical facts."""
    monkeypatch.setattr(backup_models, "FORMAT_VERSION", 9)
    contest = await _seed_contest(session, uberadmin)
    await session.commit()
    old = _rewrite(await _export(session, contest, tmp_path), tmp_path / "old.zip", version)
    restored = await _restore(session, old, uberadmin)
    assert restored.id != contest.id
    assert all(row.request_origin is None for row in (await session.scalars(select(SubmissionJudgmentAudit))).all())


async def test_v9_requires_new_columns(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing columns in a current archive are malformed, not a legacy default."""
    monkeypatch.setattr(backup_models, "FORMAT_VERSION", 9)
    contest = await _seed_contest(session, uberadmin)
    await session.commit()
    broken = _rewrite(await _export(session, contest, tmp_path), tmp_path / "broken.zip", 9)
    with pytest.raises(ContestBackupError, match="missing columns"):
        await _restore(session, broken, uberadmin)


async def test_links_remap_with_reversed_order_and_external_actor_clears(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """A clone never points to the source judgments, global actor or batch."""
    contest = await _seed_contest(session, uberadmin)
    await session.execute(
        insert(audits).values(
            id="request",
            submission_id="sub-1",
            judgment_id="judg-new",
            related_judgment_id="judg-old",
            actor_uberadmin_id=uberadmin.id,
            source_batch_id=None,
            request_origin="limit_change_batch",
            event_source="WEB",
            event_type="REJUDGE_REQUESTED",
            message="Changed problem limits.",
        )
    )
    await session.commit()
    archive = _rewrite(
        await _export(session, contest, tmp_path), tmp_path / "reversed.zip", 9, drop=False, reverse=True
    )
    await _restore(session, archive, uberadmin)
    requests = (
        await session.scalars(
            select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
        )
    ).all()
    restored = next(row for row in requests if row.id != "request")
    assert restored.actor_uberadmin_id is None and restored.source_batch_id is None
    assert restored.request_origin == "limit_change_batch" and restored.message == "Changed problem limits."
    assert restored.related_judgment_id != "judg-old" and restored.judgment_id != "judg-new"
    previous = await session.get(SubmissionJudgment, restored.related_judgment_id)
    current = await session.get(SubmissionJudgment, restored.judgment_id)
    assert previous.submission_id == current.submission_id == restored.submission_id


async def test_audit_rejects_cross_submission_link(session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path) -> None:
    """Reference validation happens before restoration writes."""
    from web.services.contest_backup_service.audit_validation import validate_judgment_audit
    from web.services.contest_backup_service.serialization import row_to_dict

    await _seed_contest(session, uberadmin)
    row = row_to_dict((await session.execute(select(audits))).first())
    row["related_judgment_id"] = "other"
    with pytest.raises(ContestBackupError, match="same submission"):
        validate_judgment_audit(
            row,
            row["judgment_id"],
            row["submission_id"],
            {"other": {"submission_id": "elsewhere"}},
            {row["actor_user_id"]: {}},
            9,
        )


async def test_contest_removal_with_linked_request(
    session: AsyncSession,
    stopped_contest: Contest,
    uberadmin: UberAdmin,
    tmp_path: Path,
) -> None:
    """The deletion graph handles both judgment and batch audit references."""
    from typing import cast

    from shared.db_schema import problem_limit_change_batches, submission_judgments
    from shared.services.valkey_service import ValkeyRuntime
    from tests.web import test_contest_removal_service as support
    from web.services.contest_removal_service import remove_inactive_contest

    stopped_contest.active = False
    await session.flush()
    await support._seed_complete_graph(session, contest_id=stopped_contest.id, uberadmin_id=uberadmin.id)
    await session.execute(
        insert(submission_judgments).values(id="predecessor", submission_id=support.SUBMISSION_ID, status="SUPERSEDED")
    )
    await session.execute(
        insert(problem_limit_change_batches).values(
            id="batch",
            contest_id=stopped_contest.id,
            problem_id=support.PROBLEM_ID,
            triggered_by_uberadmin_id=uberadmin.id,
        )
    )
    await session.execute(
        insert(audits).values(
            judgment_id=support.JUDGMENT_ID,
            submission_id=support.SUBMISSION_ID,
            related_judgment_id="predecessor",
            source_batch_id="batch",
            actor_uberadmin_id=uberadmin.id,
            request_origin="limit_change_batch",
            event_source="WEB",
            event_type="REJUDGE_REQUESTED",
        )
    )
    await session.commit()
    await remove_inactive_contest(
        session,
        contest_id=stopped_contest.id,
        actor_uberadmin_id=uberadmin.id,
        valkey_runtime=cast(ValkeyRuntime, support._SuccessfulRuntime()),
        statement_dir=tmp_path / "statements",
        testcase_dir=tmp_path / "testcases",
    )
    assert not (await session.execute(select(audits))).all()


async def test_failure_recovery_origin_survives_restore_without_linking_the_batch(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """A clone keeps the semantic origin but never points at the source instance's batch."""
    from shared.db_schema import judgment_recovery_batches

    contest = await _seed_contest(session, uberadmin)
    await session.execute(
        insert(judgment_recovery_batches).values(
            id="recovery", contest_id=contest.id, selection_mode="rows", filters={}, status="COMPLETED"
        )
    )
    await session.execute(
        insert(audits).values(
            id="recovery-request",
            submission_id="sub-1",
            judgment_id="judg-new",
            related_judgment_id="judg-old",
            recovery_batch_id="recovery",
            request_origin="failure_recovery_batch",
            event_source="WEB",
            event_type="REJUDGE_REQUESTED",
            message="Recovered after the infrastructure fix.",
        )
    )
    await session.commit()
    archive = await _export(session, contest, tmp_path)
    await _restore(session, archive, uberadmin)
    restored = next(
        row
        for row in (
            await session.scalars(
                select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
            )
        ).all()
        if row.id != "recovery-request"
    )
    assert restored.recovery_batch_id is None
    assert restored.request_origin == "failure_recovery_batch"
    assert restored.message == "Recovered after the infrastructure fix."


async def test_contest_removal_deletes_recovery_batches(
    session: AsyncSession, stopped_contest: Contest, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """Batches, items and the audit link are removed with the contest, in a safe order."""
    from typing import cast

    from shared.db_schema import judgment_recovery_batch_items, judgment_recovery_batches
    from shared.services.valkey_service import ValkeyRuntime
    from tests.web import test_contest_removal_service as support
    from web.services.contest_removal_service import remove_inactive_contest

    stopped_contest.active = False
    await session.flush()
    await support._seed_complete_graph(session, contest_id=stopped_contest.id, uberadmin_id=uberadmin.id)
    await session.execute(
        insert(judgment_recovery_batches).values(
            id="recovery", contest_id=stopped_contest.id, selection_mode="rows", filters={}, status="COMPLETED"
        )
    )
    await session.execute(
        insert(judgment_recovery_batch_items).values(
            id="item",
            batch_id="recovery",
            submission_id=support.SUBMISSION_ID,
            origin_judgment_id=support.JUDGMENT_ID,
            observed_condition="FAILED",
        )
    )
    await session.execute(
        insert(audits).values(
            judgment_id=support.JUDGMENT_ID,
            submission_id=support.SUBMISSION_ID,
            recovery_batch_id="recovery",
            request_origin="failure_recovery_batch",
            event_source="WEB",
            event_type="REJUDGE_REQUESTED",
        )
    )
    await session.commit()
    await remove_inactive_contest(
        session,
        contest_id=stopped_contest.id,
        actor_uberadmin_id=uberadmin.id,
        valkey_runtime=cast(ValkeyRuntime, support._SuccessfulRuntime()),
        statement_dir=tmp_path / "statements",
        testcase_dir=tmp_path / "testcases",
    )
    assert not (await session.execute(select(judgment_recovery_batches))).all()
    assert not (await session.execute(select(judgment_recovery_batch_items))).all()
    assert not (await session.execute(select(audits))).all()
