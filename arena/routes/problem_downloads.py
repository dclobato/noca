#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Cached public problem and sample downloads under normal access checks."""

from __future__ import annotations

from pathlib import Path

import anyio
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.dependencies.problem_export_rate_limit import arena_problem_export_rate_limit
from arena.models.arena_users import ArenaUser
from arena.routes.problem_view_helpers import _accessible_problem
from arena.services import admin_problem_io_service, problem_tc_export_service
from shared.enumerations import Environment, ProblemValidatorType
from shared.http_params import DbId
from shared.services.problem_export_cache import SAMPLE_CASES_SUFFIX, ensure_cached_export, export_cache_dir
from shared.services.problem_package import PackageError
from shared.services.problem_package.upload import safe_package_filename, temporary_package_path

UNCACHED_IN_PRODUCTION_DETAIL = "Problem export cache is not configured."
router = APIRouter(tags=["arena-problems"])


@router.get(
    "/problems/{arena_number:dbid}/sample-testcases.zip",
    name="arena_problem_sample_testcases_zip",
    dependencies=[Depends(arena_problem_export_rate_limit)],
)
async def arena_problem_sample_testcases_zip(
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Download a ZIP archive of the sample test cases for a problem.

    Layout A format: ``in/001.in`` + ``out/001.out`` (ordinal-based naming,
    zero-padded to three digits).  Requires a logged-in user.

    Args:
        arena_number: Public arena number of the problem.
        session: Async database session.

    Returns:
        Response: application/zip attachment, or 404 when the problem is
            disabled/missing or has no sample test cases.
    """
    cache_dir = settings.PUBLIC_PROBLEM_PACK_PATH
    if cache_dir is None and settings.ENVIRONMENT == Environment.PRODUCTION:
        raise HTTPException(status_code=503, detail=UNCACHED_IN_PRODUCTION_DETAIL)
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result
    sample_tcs = [tc for tc in problem.test_cases if tc.is_sample]
    if not sample_tcs:
        raise HTTPException(status_code=404, detail="No sample test cases available.")
    filename = f"sample-testcases-{arena_number}.zip"

    def _build_bytes() -> bytes:
        return problem_tc_export_service.build_sample_testcases_zip(
            problem.id,
            sample_tcs,
            settings.PROBLEM_TESTCASE_DIR,
            has_custom_validator=problem.validator_type is ProblemValidatorType.INTERACTIVE,
        )

    if cache_dir is not None:

        async def _build(destination: Path) -> None:
            data = await anyio.to_thread.run_sync(_build_bytes)
            await anyio.to_thread.run_sync(destination.write_bytes, data)

        archive_path = await ensure_cached_export(
            export_cache_dir(cache_dir),
            problem.id,
            problem.public_export_generation,
            _build,
            suffix=SAMPLE_CASES_SUFFIX,
        )
        # The archive belongs to the cache, so the response must not delete it.
        return FileResponse(archive_path, media_type="application/zip", filename=filename)

    zip_bytes = await anyio.to_thread.run_sync(_build_bytes)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/problems/{arena_number:dbid}/export",
    name="arena_problem_export",
    dependencies=[Depends(arena_problem_export_rate_limit)],
)
async def arena_problem_export(
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Download the public statement bundle for one problem.

    This mirrors the Contest side's participant-facing export: it is a
    contestant surface, not an admin one, and it ships the ``public`` package
    profile — statement, image, public test cases with their explanations, and
    sample interactions. It carries no ``problem.json``, no secret case, no
    limits, and no validator source, so it is deliberately **not** importable.

    Args:
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.

    Returns:
        Response: application/zip attachment, or 404 when the problem is
            disabled or missing.
    """
    cache_dir = settings.PUBLIC_PROBLEM_PACK_PATH
    if cache_dir is None and settings.ENVIRONMENT == Environment.PRODUCTION:
        raise HTTPException(status_code=503, detail=UNCACHED_IN_PRODUCTION_DETAIL)
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, author_info = result
    owner_name = (author_info.name if author_info else None) or ""
    filename = safe_package_filename(f"problem-{arena_number}-{problem.title}")

    async def _build(destination: Path) -> None:
        # The projection runs in a worker thread, where a lazy load would raise
        # MissingGreenlet: everything it touches must be resolved on the loop first.
        await session.refresh(problem, attribute_names=["sample_interactions"])
        await anyio.to_thread.run_sync(
            lambda: admin_problem_io_service.export_problem_package(
                problem,
                owner_name,
                settings.PROBLEM_TESTCASE_DIR,
                destination,
                profile="public",
            )
        )

    if cache_dir is not None:
        try:
            archive_path = await ensure_cached_export(
                export_cache_dir(cache_dir), problem.id, problem.public_export_generation, _build
            )
        except PackageError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # The archive belongs to the cache, so the response must not delete it.
        return FileResponse(archive_path, media_type="application/zip", filename=filename)

    with temporary_package_path() as destination:
        try:
            await _build(destination)
        except PackageError as exc:
            destination.unlink(missing_ok=True)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return FileResponse(
        destination,
        media_type="application/zip",
        filename=filename,
        background=BackgroundTask(destination.unlink, missing_ok=True),
    )
