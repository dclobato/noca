#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Write paths keep the "No source" filter sentinel out of stored sources.

The check lives in Arena's ``_validate_problem_data`` rather than in the shared
package parser: Web parses the same ``problem.json`` but discards ``source``, so
rejecting there would fail Web imports over a field Web never stores.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings as arena_settings
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_service
from arena.services.problem_source_filter import NO_SOURCE_FILTER
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.services.imageprocessing_service import ImageProcessingService
from shared.services.problem_package.metadata import parse_metadata
from tests.arena.test_admin_problem_io import _VALID_META, _build_raw_package, _import_zip
from tests.arena.test_arena_problem_detail_routes import _create_user

_RESERVED = "reserved value '__none__'"


async def _owner(session: AsyncSession, tag: str) -> ArenaUser:
    return await _create_user(
        session, name=f"Valid {tag}", email=f"source-valid-{tag}@test.example", role=ArenaRole.ARENA_JUDGE
    )


async def _create(session: AsyncSession, owner: ArenaUser, source: str | None) -> ArenaProblem:
    return await admin_problem_service.create_problem(
        session,
        caller_id=owner.id,
        title="Validated",
        source=source,
        hide_author_show_source=False,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="stmt",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        category_ids=[],
        validator_type=ProblemValidatorType.STANDARD,
    )


async def _update(session: AsyncSession, problem: ArenaProblem, source: str | None) -> ArenaProblem:
    return await admin_problem_service.update_problem(
        session,
        problem,
        title="Validated",
        source=source,
        hide_author_show_source=False,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="stmt",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        clear_image=False,
        category_ids=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [NO_SOURCE_FILTER, f"  {NO_SOURCE_FILTER}  "])
async def test_create_rejects_the_sentinel(session: AsyncSession, source: str) -> None:
    """Creating a problem whose source is the sentinel fails validation."""
    owner = await _owner(session, f"create-{len(source)}")
    with pytest.raises(ValueError, match=_RESERVED):
        await _create(session, owner, source)


@pytest.mark.asyncio
async def test_update_rejects_the_sentinel_but_not_other_case(session: AsyncSession) -> None:
    """The reservation is exact: another capitalization is an ordinary source."""
    owner = await _owner(session, "update")
    problem = await _create(session, owner, "ICPC")
    await session.commit()

    with pytest.raises(ValueError, match=_RESERVED):
        await _update(session, problem, NO_SOURCE_FILTER)
    assert problem.source == "ICPC"
    updated = await _update(session, problem, "__NONE__")

    assert updated.source == "__NONE__"


@pytest.mark.asyncio
async def test_whitespace_only_source_is_stored_as_null(session: AsyncSession) -> None:
    """A blank source becomes NULL on create and on update, never ``''``."""
    owner = await _owner(session, "blank")
    created = await _create(session, owner, "   ")
    assert created.source is None

    named = await _update(session, created, " ICPC ")
    assert named.source == "ICPC"
    cleared = await _update(session, named, "\t ")
    assert cleared.source is None


@pytest.mark.asyncio
async def test_arena_package_import_rejects_the_sentinel(session: AsyncSession) -> None:
    """An Arena import runs the same validation and refuses the sentinel."""
    owner = await _owner(session, "import")
    zip_bytes = _build_raw_package(
        {
            "problem.json": json.dumps({**_VALID_META, "source": NO_SOURCE_FILTER}),
            "statement.md": "# X\n\nbody\n",
            "in/001.in": "1\n",
            "out/001.out": "1\n",
        }
    )
    with pytest.raises(ValueError, match=_RESERVED):
        await _import_zip(
            session,
            zip_bytes=zip_bytes,
            caller_id=owner.id,
            image_service=ImageProcessingService(),
            testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
        )


def test_shared_package_parser_still_accepts_the_sentinel() -> None:
    """The shared format is unchanged, so a Web import of such a package still works."""
    metadata = parse_metadata({**_VALID_META, "source": NO_SOURCE_FILTER})

    assert metadata.source == NO_SOURCE_FILTER
