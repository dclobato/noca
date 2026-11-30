#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest backup handling of ``tasks.auto_concluded`` (format version 9, #360)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import tasks as tasks_t
from tests.web.test_contest_backup_service import _export, _restore, _seed_contest
from web.models.contest import Contest, Task
from web.models.users import UberAdmin, User
from web.services.contest_backup_service import ContestBackupError
from web.services.contest_backup_service import models as backup_models


def _rewrite_tasks(zip_path: Path, target: Path, *, version: int | None, drop_auto_concluded: bool) -> Path:
    """Copy an archive, optionally relabelling it and stripping ``auto_concluded``."""
    with zipfile.ZipFile(zip_path) as source, zipfile.ZipFile(target, "w") as out:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "manifest.json" and version is not None:
                manifest = json.loads(data)
                manifest["format_version"] = version
                data = json.dumps(manifest).encode("utf-8")
            elif info.filename == "tasks.json" and drop_auto_concluded:
                rows = json.loads(data)
                for row in rows:
                    row.pop("auto_concluded", None)
                data = json.dumps(rows).encode("utf-8")
            out.writestr(info.filename, data)
    return target


async def _restored_task(session: AsyncSession, contest: Contest) -> Task:
    return (
        await session.execute(select(Task).join(User, Task.team_id == User.id).where(User.contest_id == contest.id))
    ).scalar_one()


@pytest.mark.asyncio
async def test_auto_concluded_round_trips(session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path) -> None:
    contest = await _seed_contest(session, uberadmin)
    await session.execute(update(tasks_t).where(tasks_t.c.id == "tk-1").values(auto_concluded=True))
    await session.commit()

    restored = await _restore(session, await _export(session, contest, tmp_path), uberadmin)

    assert (await _restored_task(session, restored)).auto_concluded is True


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [7, 8])
async def test_an_older_archive_without_auto_concluded_restores_as_false(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, version: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archives from before version 9 lack the column; their tasks restore as not auto-concluded."""
    monkeypatch.setattr(backup_models, "FORMAT_VERSION", 9)
    contest = await _seed_contest(session, uberadmin)
    await session.commit()
    zip_path = await _export(session, contest, tmp_path)
    old_path = _rewrite_tasks(zip_path, tmp_path / f"v{version}.zip", version=version, drop_auto_concluded=True)

    restored = await _restore(session, old_path, uberadmin)

    assert (await _restored_task(session, restored)).auto_concluded is False


@pytest.mark.asyncio
async def test_a_current_archive_missing_auto_concluded_is_refused(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """A version 9 archive must state the column; omitting it is malformed, not defaulted."""
    contest = await _seed_contest(session, uberadmin)
    await session.commit()
    zip_path = await _export(session, contest, tmp_path)
    broken = _rewrite_tasks(zip_path, tmp_path / "broken.zip", version=None, drop_auto_concluded=True)

    with pytest.raises(ContestBackupError, match="missing columns: auto_concluded"):
        await _restore(session, broken, uberadmin, slug="broken", name="Broken")
