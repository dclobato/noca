#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest backups carry checker reference outputs as canonical, optional text.

A checker case's ``.out`` is present (possibly empty) or absent, independently per
case. Backup must ship every present one, restore must keep absent and empty apart
with matching sizes, and both validation stages must refuse an archive that breaks
the contract before anything is written.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import contest_languages as contest_languages_t
from shared.db_schema import languages as languages_t
from shared.enumerations import ProblemValidatorType
from shared.services.testcase_files import get_testcase_path, save_testcase_reference
from web.config import settings
from web.models.contest import Contest
from web.models.problem import Problem, ProblemTestCase
from web.models.users import UberAdmin
from web.services.contest_backup_service import (
    ContestBackupError,
    build_contest_backup,
    import_contest_backup,
    importing,
)
from web.services.problem_service.files import save_md_statement, save_testcase_files

LANGUAGE_ID = "python3"
CHECKER_DIR = "problems/001"

# ordinal -> (stored .ref, is_sample); None is an absent reference.
REFERENCES: dict[int, tuple[bytes | None, bool]] = {
    1: ("olá \U0001f30d\ncafé\n".encode(), True),
    2: (b"", False),
    3: (None, True),
    4: (b"42", False),
}


def _out(ordinal: int) -> str:
    return f"{CHECKER_DIR}/reference/{ordinal:03d}.ref"


async def _seed_checker_contest(session: AsyncSession, uberadmin: UberAdmin) -> Contest:
    """A finished contest with one checker problem whose cases cover every reference state."""
    await session.execute(
        insert(languages_t).values(
            id=LANGUAGE_ID,
            name="Python 3",
            icon="python",
            compile_image="img:compile",
            run_image="img:run",
            run_cmd=["python3", "/src.py"],
            source_filename="src.py",
            artifact_path="/src.py",
        )
    )
    contest = Contest(
        contest_name="Checker Source",
        contest_url="http://checker.example.com",
        login_slug="checker-source",
        start_time=datetime.now(UTC) - timedelta(hours=5),
        duration_minutes=60,
        stop_answers_after=60,
        stop_updating_scoreboard=60,
        clarifications_timeout_minutes=10,
        created_by_uberadmin_id=uberadmin.id,
    )
    session.add(contest)
    await session.flush()
    await session.execute(insert(contest_languages_t).values(contest_id=contest.id, language_id=LANGUAGE_ID))
    problem = Problem(
        contest_id=contest.id,
        title="Checker Problem",
        ordinal=1,
        color="#123abc",
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    session.add(problem)
    await session.flush()
    save_md_statement(problem.id, "# Checker\n", settings.PROBLEM_STATEMENT_DIR)
    for ordinal, (output, is_sample) in REFERENCES.items():
        in_size, out_size = save_testcase_files(
            problem.id,
            ordinal,
            f"{ordinal}\n".encode(),
            b"sample output\n" if is_sample else None,
            settings.PROBLEM_TESTCASE_DIR,
        )
        ref_size = (
            save_testcase_reference(problem.id, ordinal, output, settings.PROBLEM_TESTCASE_DIR)
            if output is not None
            else None
        )
        session.add(
            ProblemTestCase(
                problem_id=problem.id,
                ordinal=ordinal,
                is_sample=is_sample,
                input_size_bytes=in_size,
                output_size_bytes=out_size,
                reference_size_bytes=ref_size,
            )
        )
    await session.commit()
    return contest


async def _export(session: AsyncSession, contest: Contest, tmp_path: Path) -> Path:
    destination = tmp_path / "backup.zip"
    await build_contest_backup(session, contest, destination, include_password_hashes=False, include_media=False)
    return destination


async def _restore(session: AsyncSession, zip_path: Path, uberadmin: UberAdmin) -> Contest:
    result = await import_contest_backup(
        session,
        zip_path,
        actor_uberadmin=uberadmin,
        new_name="Restored",
        new_slug="restored",
        testcase_dir=settings.PROBLEM_TESTCASE_DIR,
        statement_dir=settings.PROBLEM_STATEMENT_DIR,
    )
    return (await session.execute(select(Contest).where(Contest.id == result.contest_id))).scalar_one()


def _rewrite(src: Path, dst: Path, *, replace: dict[str, bytes] | None = None, drop: str | None = None) -> Path:
    """Copy an archive, replacing or dropping members."""
    replace = replace or {}
    with zipfile.ZipFile(src) as archive:
        members = {name: archive.read(name) for name in archive.namelist() if name != drop}
    members.update(replace)
    with zipfile.ZipFile(dst, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return dst


async def _restored_cases(session: AsyncSession, contest: Contest) -> dict[int, tuple[bytes | None, int | None]]:
    """Each restored case's on-disk ``.out`` (``None`` when absent) and stored output size."""
    problem = (await session.execute(select(Problem).where(Problem.contest_id == contest.id))).scalar_one()
    cases = (
        (await session.execute(select(ProblemTestCase).where(ProblemTestCase.problem_id == problem.id))).scalars().all()
    )
    result: dict[int, tuple[bytes | None, int | None]] = {}
    for case in cases:
        path = get_testcase_path(problem.id, case.ordinal, "ref", settings.PROBLEM_TESTCASE_DIR)
        result[case.ordinal] = (path.read_bytes() if path.exists() else None, case.reference_size_bytes)
    return result


async def test_a_checker_backup_ships_every_present_reference_with_its_digest(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_checker_contest(session, uberadmin)
    path = await _export(session, contest, tmp_path)

    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        digests = json.loads(archive.read(f"{CHECKER_DIR}/problem.json"))["sha256"]
        for ordinal, (output, is_sample) in REFERENCES.items():
            sample_member = f"{CHECKER_DIR}/out/{ordinal:03d}.out"
            if is_sample:
                assert archive.read(sample_member) == b"sample output\n"
            else:
                assert sample_member not in names
            if output is None:
                assert _out(ordinal) not in names
                assert f"reference/{ordinal:03d}.ref" not in digests
            else:
                assert archive.read(_out(ordinal)) == output
                assert digests[f"reference/{ordinal:03d}.ref"] == hashlib.sha256(output).hexdigest()


async def test_restore_keeps_absent_empty_and_unicode_references_apart(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_checker_contest(session, uberadmin)
    restored = await _restore(session, await _export(session, contest, tmp_path), uberadmin)

    assert await _restored_cases(session, restored) == {
        ordinal: (output, None if output is None else len(output)) for ordinal, (output, _s) in REFERENCES.items()
    }


@pytest.mark.parametrize(
    "raw,canonical",
    [(b"a\r\nb\r\n", b"a\nb\n"), (b"a\rb", b"a\nb"), (b"a\nb\n", b"a\nb\n")],
    ids=["crlf", "lone-cr", "lf"],
)
async def test_restore_normalizes_line_endings_and_records_the_normalized_size(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, raw: bytes, canonical: bytes
) -> None:
    contest = await _seed_checker_contest(session, uberadmin)
    crafted = _rewrite(await _export(session, contest, tmp_path), tmp_path / "crafted.zip", replace={_out(4): raw})

    restored = await _restore(session, crafted, uberadmin)

    assert (await _restored_cases(session, restored))[4] == (canonical, len(canonical))


async def test_an_invalid_utf8_reference_is_refused_before_anything_is_written(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contest = await _seed_checker_contest(session, uberadmin)
    crafted = _rewrite(
        await _export(session, contest, tmp_path), tmp_path / "crafted.zip", replace={_out(1): b"ok\xff\xfe"}
    )
    contests_before = await session.scalar(select(func.count()).select_from(Contest))
    restore_calls: list[object] = []

    async def _no_restore(*args: object, **kwargs: object) -> None:
        restore_calls.append(args)

    # The write phase must never start: every row and file is created inside it.
    monkeypatch.setattr(importing, "restore_contest", _no_restore)

    with pytest.raises(ContestBackupError, match=r"problems/001/reference/001\.ref.*not valid UTF-8"):
        await _restore(session, crafted, uberadmin)

    assert await session.scalar(select(func.count()).select_from(Contest)) == contests_before
    assert restore_calls == []


async def test_a_reference_member_without_an_output_size_is_refused(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_checker_contest(session, uberadmin)
    crafted = _rewrite(await _export(session, contest, tmp_path), tmp_path / "crafted.zip", replace={_out(3): b"x"})

    with pytest.raises(ContestBackupError, match=r"reference/003\.ref.*presence does not match"):
        await _restore(session, crafted, uberadmin)


async def test_an_output_size_without_its_reference_member_is_refused(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    contest = await _seed_checker_contest(session, uberadmin)
    crafted = _rewrite(await _export(session, contest, tmp_path), tmp_path / "crafted.zip", drop=_out(2))

    with pytest.raises(ContestBackupError, match=r"reference/002\.ref.*presence does not match"):
        await _restore(session, crafted, uberadmin)
