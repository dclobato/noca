#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Cached public problem and sample downloads under normal access checks."""

from __future__ import annotations

from functools import partial
from pathlib import Path

import anyio
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.dependencies.problem_export_rate_limit import arena_problem_export_rate_limit
from arena.models.arena_users import ArenaUser
from arena.routes.problem_view_helpers import _accessible_problem, recheck_arena_problem_access
from arena.services import admin_problem_io_service, problem_tc_export_service
from shared.enumerations import Environment
from shared.http_params import DbId
from shared.services.locked_archive_snapshot import (
    read_locked_export_metadata,
    snapshot_public_export,
)
from shared.services.locked_testcase_reads import (
    TestCaseNotPublic,
    TestCaseReadUnavailable,
    read_unavailable_error,
)
from shared.services.pinned_file import open_pinned_file, pinned_file_response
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

    Layout A format: ``in/0001.in`` + ``out/0001.out`` (four-digit minimum).  Requires a logged-in user.

    Args:
        arena_number: Public arena number of the problem.
        current_user: Authenticated Arena user.
        session: Async database session.

    Returns:
        Response: application/zip attachment streamed from a pinned handle, or
            404 when the problem is disabled/missing or has no sample test cases.

    Raises:
        HTTPException: 409 when a required sample file is missing, or 503 with
            ``Retry-After`` when test data is temporarily unavailable.
    """
    cache_dir = settings.PUBLIC_PROBLEM_PACK_PATH
    if cache_dir is None and settings.ENVIRONMENT == Environment.PRODUCTION:
        raise HTTPException(status_code=503, detail=UNCACHED_IN_PRODUCTION_DETAIL)
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    access_recheck = recheck_arena_problem_access(session, problem, current_user)
    try:
        meta = await read_locked_export_metadata(
            session,
            domain="arena",
            problem_id=problem.id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=access_recheck,
        )
    except TestCaseNotPublic as exc:
        raise HTTPException(status_code=404, detail="Problem not found") from exc
    except TestCaseReadUnavailable as exc:
        raise read_unavailable_error() from exc

    if not meta.has_samples:
        raise HTTPException(status_code=404, detail="No sample test cases available.")
    filename = f"sample-testcases-{arena_number}.zip"

    async def _build(destination: Path) -> int:
        snapshot = await snapshot_public_export(
            session,
            domain="arena",
            problem_id=problem.id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            include_statement_and_interactions=False,
            recheck=access_recheck,
        )
        try:
            if not snapshot.cases:
                raise HTTPException(status_code=404, detail="No sample test cases available.")
            try:
                await anyio.to_thread.run_sync(
                    partial(problem_tc_export_service.build_sample_testcases_zip_from_snapshot, snapshot, destination)
                )
            except FileNotFoundError as exc:
                raise HTTPException(status_code=409, detail="A required sample test-case file is missing.") from exc
            return snapshot.public_export_generation
        finally:
            await anyio.to_thread.run_sync(snapshot.close)

    if cache_dir is not None:
        try:
            pinned = await ensure_cached_export(
                export_cache_dir(cache_dir),
                problem.id,
                meta.public_export_generation,
                _build,
                suffix=SAMPLE_CASES_SUFFIX,
                filename=filename,
            )
        except TestCaseNotPublic as exc:
            raise HTTPException(status_code=404, detail="Problem not found") from exc
        except TestCaseReadUnavailable as exc:
            raise read_unavailable_error() from exc
        return pinned_file_response(pinned, media_type="application/zip")

    with temporary_package_path() as destination:
        try:
            await _build(destination)
            pinned = await open_pinned_file(destination, filename)
        except TestCaseNotPublic as exc:
            raise HTTPException(status_code=404, detail="Problem not found") from exc
        except TestCaseReadUnavailable as exc:
            raise read_unavailable_error() from exc
        finally:
            destination.unlink(missing_ok=True)
    return pinned_file_response(pinned, media_type="application/zip")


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
        Response: application/zip attachment streamed from a pinned handle, or
            404 when the problem is disabled or missing.
    """
    cache_dir = settings.PUBLIC_PROBLEM_PACK_PATH
    if cache_dir is None and settings.ENVIRONMENT == Environment.PRODUCTION:
        raise HTTPException(status_code=503, detail=UNCACHED_IN_PRODUCTION_DETAIL)
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result
    filename = safe_package_filename(f"problem-{arena_number}-{problem.title}")

    access_recheck = recheck_arena_problem_access(session, problem, current_user)
    try:
        meta = await read_locked_export_metadata(
            session,
            domain="arena",
            problem_id=problem.id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=access_recheck,
        )
    except TestCaseNotPublic as exc:
        raise HTTPException(status_code=404, detail="Problem not found") from exc
    except TestCaseReadUnavailable as exc:
        raise read_unavailable_error() from exc

    async def _build(destination: Path) -> int:
        snapshot = await snapshot_public_export(
            session,
            domain="arena",
            problem_id=problem.id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=access_recheck,
        )
        try:
            await anyio.to_thread.run_sync(
                partial(admin_problem_io_service.export_public_problem_package_from_snapshot, snapshot, destination)
            )
            return snapshot.public_export_generation
        finally:
            await anyio.to_thread.run_sync(snapshot.close)

    if cache_dir is not None:
        try:
            pinned = await ensure_cached_export(
                export_cache_dir(cache_dir),
                problem.id,
                meta.public_export_generation,
                _build,
                filename=filename,
            )
        except PackageError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except TestCaseNotPublic as exc:
            raise HTTPException(status_code=404, detail="Problem not found") from exc
        except TestCaseReadUnavailable as exc:
            raise read_unavailable_error() from exc
        return pinned_file_response(pinned, media_type="application/zip")

    with temporary_package_path() as destination:
        try:
            await _build(destination)
            pinned = await open_pinned_file(destination, filename)
        except PackageError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except TestCaseNotPublic as exc:
            raise HTTPException(status_code=404, detail="Problem not found") from exc
        except TestCaseReadUnavailable as exc:
            raise read_unavailable_error() from exc
        finally:
            destination.unlink(missing_ok=True)
    return pinned_file_response(pinned, media_type="application/zip")
