#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Locked snapshots of every public field written into contestant-facing archives.

Public problem packages (``profile="public"``) and Arena sample ZIPs must never
combine stale ORM metadata or unlocked ordinal file reads with a newer
``public_export_generation``. :func:`snapshot_public_export` holds ``FOR SHARE``
on the problem row (blocking both directory swaps and non-key metadata updates
such as ``bump_public_export_generation``) behind the edit-journal fence, reads
every generation-covered public field from fresh Core queries, hard-links the
public test-case files into an ephemeral directory under
``<testcase_dir>/.noca-export-snapshots``, and copies any Web statement file
directly via ``shutil.copy2`` (keeping cross-mount ``EXDEV`` out of
``testcase_files._NO_HARDLINK_ROOTS``).
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import time
from base64 import b64decode
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

import anyio
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import arena_sample_interactions, problem_sample_interactions
from shared.enumerations import ProblemValidatorType
from shared.services.locked_testcase_reads import (
    Recheck,
    TestCaseNotPublic,
    locked_problem_connection,
    tables_for_domain,
)
from shared.services.problem_image import export_image_filename
from shared.services.problem_package.constants import FORMAT_VERSION
from shared.services.problem_package.errors import PackageError
from shared.services.problem_package.model import (
    PackageImage,
    PackageMetadata,
    PackageStatement,
    PackageTestCase,
    ProblemPackage,
)
from shared.services.problem_package.promotion import ImportDomain
from shared.services.problem_package.testcase_output_policy import (
    TestCaseOutputPolicy,
    output_policy_for,
    ships_output,
)
from shared.services.sample_interactions import PackagedInteraction
from shared.services.testcase_files import get_testcase_path, link_or_copy_file

logger = logging.getLogger(__name__)

#: Subdirectory of ``testcase_dir`` holding ephemeral export snapshots.
EXPORT_SNAPSHOTS_DIRNAME = ".noca-export-snapshots"

#: Prefix for individual snapshot directories under :data:`EXPORT_SNAPSHOTS_DIRNAME`.
_SNAPSHOT_PREFIX = "snap-"

#: Age threshold after which an orphaned snapshot directory is pruned.
_STALE_SNAPSHOT_SECONDS = 3600.0


@dataclass(frozen=True, slots=True)
class PublicCaseDescriptor:
    """One public sample case captured in a locked export snapshot.

    Attributes:
        ordinal: 1-based ordinal of the case.
        explanation: Optional Markdown explanation.
        input_path: Snapshot path to ``NNN.in``, or ``None`` if absent on disk.
        output_path: Snapshot path to ``NNN.out``, or ``None`` if absent or not
            applicable to the strategy.
    """

    ordinal: int
    explanation: str | None
    input_path: Path | None
    output_path: Path | None


@dataclass(frozen=True, slots=True)
class LockedExportMetadata:
    """Brief locked metadata read before checking the per-problem export cache.

    Attributes:
        validator_type: Problem validation strategy read under ``FOR SHARE``.
        public_export_generation: Generation read under ``FOR SHARE``.
        has_samples: Whether at least one public sample case exists.
    """

    validator_type: ProblemValidatorType
    public_export_generation: int
    has_samples: bool


@dataclass(slots=True)
class PublicExportSnapshot:
    """Self-contained, coherent snapshot of every public archive input.

    Owns ``snapshot_dir`` and removes it on :meth:`close` or context-manager exit.
    """

    problem_id: str
    validator_type: ProblemValidatorType
    public_export_generation: int
    title: str
    cases: tuple[PublicCaseDescriptor, ...]
    interactions: tuple[PackagedInteraction, ...]
    statement_md: str | None
    statement_path: Path | None
    image_b64: str | None
    image_mime: str | None
    image_caption: str | None
    snapshot_dir: Path

    def close(self) -> None:
        """Delete the ephemeral snapshot directory; safe to call repeatedly."""
        shutil.rmtree(self.snapshot_dir, ignore_errors=True)

    def __enter__(self) -> PublicExportSnapshot:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


def _prune_stale_snapshots(snapshots_root: Path) -> None:
    """Best-effort cleanup of orphaned snapshot directories older than 1 hour."""
    cutoff = time.time() - _STALE_SNAPSHOT_SECONDS
    try:
        entries = list(snapshots_root.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(_SNAPSHOT_PREFIX) or not entry.is_dir():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _active_web_statement(problem_id: str, statement_dir: Path) -> Path | None:
    """Return the active Web statement file, preferring Markdown over PDF."""
    md_path = statement_dir / f"{problem_id}-statement.md"
    if md_path.exists():
        return md_path
    pdf_path = statement_dir / f"{problem_id}-statement.pdf"
    if pdf_path.exists():
        return pdf_path
    return None


def _materialize_snapshot_files(
    *,
    problem_id: str,
    testcase_dir: Path,
    statement_dir: Path | None,
    output_policy: TestCaseOutputPolicy,
    raw_cases: list[tuple[int, str | None]],
) -> tuple[Path, tuple[PublicCaseDescriptor, ...], Path | None]:
    """Create the snapshot directory and link/copy all public files into it."""
    snapshots_root = testcase_dir / EXPORT_SNAPSHOTS_DIRNAME
    snapshots_root.mkdir(parents=True, exist_ok=True)
    _prune_stale_snapshots(snapshots_root)
    snapshot_dir = Path(tempfile.mkdtemp(prefix=_SNAPSHOT_PREFIX, dir=snapshots_root))
    try:
        descriptors: list[PublicCaseDescriptor] = []
        for ordinal, explanation in raw_cases:
            src_in = get_testcase_path(problem_id, ordinal, "in", testcase_dir)
            in_dst: Path | None = None
            if src_in.is_file():
                in_dst = snapshot_dir / f"{ordinal:03d}.in"
                link_or_copy_file(src_in, in_dst, testcase_dir)

            out_dst: Path | None = None
            if output_policy is not TestCaseOutputPolicy.IGNORED:
                src_out = get_testcase_path(problem_id, ordinal, "out", testcase_dir)
                if src_out.is_file():
                    out_dst = snapshot_dir / f"{ordinal:03d}.out"
                    link_or_copy_file(src_out, out_dst, testcase_dir)

            descriptors.append(
                PublicCaseDescriptor(
                    ordinal=ordinal,
                    explanation=explanation,
                    input_path=in_dst,
                    output_path=out_dst,
                )
            )

        statement_dst: Path | None = None
        if statement_dir is not None:
            active_stmt = _active_web_statement(problem_id, statement_dir)
            if active_stmt is not None:
                # Statements live on a separate bind mount in production; copy directly
                # without calling link_or_copy_file so EXDEV never disables hard-linked
                # test-case staging for testcase_dir.
                statement_dst = snapshot_dir / f"statement{active_stmt.suffix}"
                shutil.copy2(active_stmt, statement_dst)

        return snapshot_dir, tuple(descriptors), statement_dst
    except BaseException:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        raise


async def read_locked_export_metadata(
    session: AsyncSession,
    *,
    domain: ImportDomain,
    problem_id: str,
    testcase_dir: Path,
    recheck: Recheck | None = None,
) -> LockedExportMetadata:
    """Read ``public_export_generation`` and sample presence under ``FOR SHARE``.

    Args:
        session: Caller's active async database session.
        domain: ``"contest"`` or ``"arena"``.
        problem_id: Problem primary key.
        testcase_dir: Domain-specific test-case root.
        recheck: Optional under-lock access check; refuses by raising.

    Returns:
        LockedExportMetadata: Locked strategy, generation, and sample presence.

    Raises:
        TestCaseNotPublic: If the problem row does not exist or ``recheck`` refuses.
        TestCaseReadUnavailable: If the lock timed out or an edit journal fences
            the problem's directory.
    """
    _, case_table = tables_for_domain(domain)
    async with locked_problem_connection(
        session,
        domain=domain,
        problem_id=problem_id,
        testcase_dir=testcase_dir,
        recheck=recheck,
        block_metadata_updates=True,
    ) as (conn, locked_row):
        has_samples = bool(
            await conn.scalar(
                select(
                    exists().where(
                        case_table.c.problem_id == problem_id,
                        case_table.c.is_sample.is_(True),
                    )
                )
            )
        )
        return LockedExportMetadata(
            validator_type=locked_row.validator_type,
            public_export_generation=locked_row.public_export_generation,
            has_samples=has_samples,
        )


async def snapshot_public_export(
    session: AsyncSession,
    *,
    domain: ImportDomain,
    problem_id: str,
    testcase_dir: Path,
    statement_dir: Path | None = None,
    include_statement_and_interactions: bool = True,
    recheck: Recheck | None = None,
) -> PublicExportSnapshot:
    """Capture every public archive input coherently under ``FOR SHARE``.

    Args:
        session: Caller's active async database session.
        domain: ``"contest"`` or ``"arena"``.
        problem_id: Problem primary key.
        testcase_dir: Domain-specific test-case root.
        statement_dir: Web statement directory (``None`` for Arena or sample-only ZIPs).
        include_statement_and_interactions: Whether to snapshot statement and
            visible sample interactions (``False`` for Arena sample-case ZIPs).
        recheck: Optional under-lock access check; refuses by raising.

    Returns:
        PublicExportSnapshot: Coherent snapshot owning an ephemeral directory
        that the caller must close (e.g. via ``with snapshot:``).

    Raises:
        TestCaseNotPublic: If the problem row does not exist or ``recheck`` refuses.
        TestCaseReadUnavailable: If the lock timed out or an edit journal fences
            the problem's directory.
    """
    problem_table, case_table = tables_for_domain(domain)
    interaction_table = arena_sample_interactions if domain == "arena" else problem_sample_interactions

    async with locked_problem_connection(
        session,
        domain=domain,
        problem_id=problem_id,
        testcase_dir=testcase_dir,
        recheck=recheck,
        block_metadata_updates=True,
    ) as (conn, locked_row):
        columns = [
            problem_table.c.title,
            problem_table.c.problem_image_base64,
            problem_table.c.problem_image_mime,
            problem_table.c.problem_image_caption,
        ]
        if domain == "arena":
            columns.append(problem_table.c.problem_statement)
        meta_row = (await conn.execute(select(*columns).where(problem_table.c.id == problem_id))).one_or_none()
        if meta_row is None:
            raise TestCaseNotPublic(problem_id)

        raw_cases: list[tuple[int, str | None]] = []
        if locked_row.validator_type is not ProblemValidatorType.INTERACTIVE:
            case_rows = (
                await conn.execute(
                    select(case_table.c.ordinal, case_table.c.explanation)
                    .where(case_table.c.problem_id == problem_id, case_table.c.is_sample.is_(True))
                    .order_by(case_table.c.ordinal)
                )
            ).all()
            raw_cases = [(int(row.ordinal), row.explanation) for row in case_rows]

        interactions: tuple[PackagedInteraction, ...] = ()
        if include_statement_and_interactions and locked_row.validator_type is ProblemValidatorType.INTERACTIVE:
            inter_rows = (
                await conn.execute(
                    select(interaction_table.c.transcript, interaction_table.c.explanation)
                    .where(
                        interaction_table.c.problem_id == problem_id,
                        interaction_table.c.hidden_at.is_(None),
                    )
                    .order_by(interaction_table.c.ordinal, interaction_table.c.id)
                )
            ).all()
            interactions = tuple(PackagedInteraction(row.transcript, row.explanation) for row in inter_rows)

        snapshot_dir, descriptors, statement_path = await anyio.to_thread.run_sync(
            lambda: _materialize_snapshot_files(
                problem_id=problem_id,
                testcase_dir=testcase_dir,
                statement_dir=statement_dir if include_statement_and_interactions else None,
                output_policy=output_policy_for(locked_row.validator_type),
                raw_cases=raw_cases,
            )
        )

        return PublicExportSnapshot(
            problem_id=problem_id,
            validator_type=locked_row.validator_type,
            public_export_generation=locked_row.public_export_generation,
            title=str(meta_row.title),
            cases=descriptors,
            interactions=interactions,
            statement_md=(meta_row.problem_statement or "") if domain == "arena" else None,
            statement_path=statement_path,
            image_b64=meta_row.problem_image_base64,
            image_mime=meta_row.problem_image_mime,
            image_caption=meta_row.problem_image_caption,
            snapshot_dir=snapshot_dir,
        )


def public_snapshot_to_package(snapshot: PublicExportSnapshot, *, statement: PackageStatement) -> ProblemPackage:
    """Project a locked :class:`PublicExportSnapshot` onto a ``public`` :class:`ProblemPackage`.

    Shared by both Web and Arena public export builders so missing sample inputs
    or outputs follow the single :func:`ships_output` policy for every strategy
    (both standard and output-checker samples require ``.out``).

    Args:
        snapshot: Coherent snapshot captured under ``FOR SHARE``.
        statement: Statement representation for the owning domain.

    Returns:
        ProblemPackage: Ready for ``build_package(..., profile="public")``.

    Raises:
        PackageError: If a required sample input or output file is absent from
            ``snapshot``.
    """
    requires_output = ships_output(output_policy_for(snapshot.validator_type), is_sample=True)
    cases: list[PackageTestCase] = []
    for desc in snapshot.cases:
        if desc.input_path is None:
            raise PackageError(f"Cannot export: test case {desc.ordinal} input is missing.")
        if requires_output and desc.output_path is None:
            raise PackageError(f"Cannot export: sample test case {desc.ordinal} has no output.")
        cases.append(
            PackageTestCase(
                ordinal=desc.ordinal,
                is_sample=True,
                input_path=desc.input_path,
                output_path=desc.output_path if requires_output else None,
                explanation=desc.explanation,
                reference_path=None,
            )
        )

    image = None
    if snapshot.image_b64:
        image = PackageImage(
            member=export_image_filename(snapshot.image_mime),
            path=None,
            mime=snapshot.image_mime or "image/png",
            data=b64decode(snapshot.image_b64),
        )

    metadata = PackageMetadata(
        format_version=FORMAT_VERSION,
        validator_type=snapshot.validator_type,
        title=snapshot.title,
        author=None,
        notes=None,
        source=None,
        license=None,
        color=None,
        hide_author_show_source=False,
        statement_language=None,
        expected_difficulty=None,
        time_limit_ms=0,
        memory_limit_kb=0,
        pids_limit=0,
        output_limit_in_bytes=0,
        categories=(),
        collection=None,
        sample_testcases=tuple(case.ordinal for case in cases),
        image=image.member if image is not None else None,
        image_caption=snapshot.image_caption,
        language_limits={},
        custom_validator=None,
        sha256={},
        editorial=None,
        editorial_release_policy=None,
    )
    return ProblemPackage(
        metadata=metadata,
        statement=statement,
        test_cases=tuple(cases),
        image=image,
        validator=None,
        interactions=snapshot.interactions,
        warnings=(),
        editorial=None,
    )
