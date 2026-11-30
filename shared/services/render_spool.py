#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Content-addressed spool shared by render producers and the renderer worker.

The renderer (``noca-renderer``) never reads NOCA's schema: a producer (Web
or Arena) normalizes what it wants printed into a *job directory*,
names it by a hash of everything that determines the output, and pushes only
that hash onto Valkey. The renderer turns the directory into an A4 PDF and
publishes it to the cache under the same hash.

Layout below ``NOCA_SPOOL_DIR``::

    jobs/<render-hash>/job.json      template name and its plain-text fields
    jobs/<render-hash>/index.md      normalized Markdown body
    jobs/<render-hash>/img/<name>    images the template embeds
    cache/<render-hash>.pdf          rendered output
    cache/<render-hash>.pdf.sha256   integrity sidecar

The hash covers the Markdown, the template with its fields, structured data,
and image digests, and :data:`RENDER_TEMPLATE_VERSION`, so a changed input or a changed print template
is a different key and the cache never needs invalidating. Because the key is
content-derived, materializing a job is idempotent and a lost queue entry is
recovered by simply asking again.

Nothing in the spool is authoritative, so the renderer prunes it: a cached PDF
nobody has asked for within the configured age, and a job directory or staging
leftover nobody could still be waiting for. A cache hit refreshes its sidecar's
mtime, which is what "asked for" means.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from shared.services.durable_fs import fsync_directory, write_file_durably

#: At release, bump once through bump-version if rendering changes the output,
#: so every cached PDF built from the old templates stops matching.
RENDER_TEMPLATE_VERSION = "10"

JOB_MANIFEST_NAME = "job.json"
JOB_MARKDOWN_NAME = "index.md"
JOB_IMAGE_DIR = "img"

#: Age after which a job directory or a temporary leftover is abandoned. A job
#: outlives its producer's deadline (at most an hour) only when nobody waits for
#: it any more, and a reused job has its mtime refreshed by :meth:`RenderSpool.materialize`.
STALE_JOB_AGE_SECONDS = 24 * 3600

_PDF_SUFFIX = ".pdf"
_SIDECAR_SUFFIX = ".pdf.sha256"
_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_IMAGE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.(?:png|jpe?g|gif|webp)$")


class RenderTemplate(StrEnum):
    """Print templates the renderer knows; producers may name no other."""

    DOCUMENT = "document"
    COVER = "cover"
    PROBLEM = "problem"
    CONTEST_REPORT = "contest_report"
    CONTEST_RECORDS = "contest_records"
    CONTEST_EVENTS = "contest_events"
    SUBMISSIONS_HISTORY = "submissions_history"
    SUBMISSION_EVOLUTION = "submission_evolution"
    PROBLEM_SET_REPORT = "problem_set_report"


class RenderSpoolError(RuntimeError):
    """Raised when a job directory or cached PDF is missing or malformed."""


@dataclass(frozen=True, slots=True)
class RenderJobSpec:
    """Everything that determines one rendered PDF.

    Attributes:
        template: The renderer page template.
        markdown: Markdown body, rendered through the shared Markdown pipeline.
        fields: Plain-text values the template places verbatim (escaped), such
            as the cover's contest name. Never interpreted as Markdown or HTML.
        data: JSON-serializable structure a template lays out, such as a
            problem's sample cases. Strings in it are escaped like ``fields``,
            except where the template names a value as Markdown.
        images: Image bytes by file name (``[a-z0-9_-]+`` plus a png, jpg,
            gif, or webp extension); the template embeds them itself, so
            Chromium never fetches an image.
        footer_credit: Plain text the renderer stamps in the bottom-left corner
            of every page after printing (see :mod:`shared.services.pdf_footer`).
        number_pages: Whether the renderer stamps page numbers in the
            bottom-right corner when the output has more than one page.
    """

    template: RenderTemplate
    markdown: str = ""
    fields: dict[str, str] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    images: dict[str, bytes] = field(default_factory=dict)
    footer_credit: str = ""
    number_pages: bool = False

    def __post_init__(self) -> None:
        """Reject image names that are not safe file names."""
        for name in self.images:
            if not _IMAGE_NAME_PATTERN.fullmatch(name):
                raise RenderSpoolError(f"Invalid render image name: {name!r}")

    def manifest(self) -> dict[str, object]:
        """Return the canonical manifest written to ``job.json`` (without the body).

        The footer keys appear only when set, so jobs without a footer keep the
        hashes (and cached PDFs) they had before footers existed.
        """
        manifest: dict[str, object] = {
            "template_version": RENDER_TEMPLATE_VERSION,
            "template": self.template.value,
            "fields": dict(sorted(self.fields.items())),
            "data": self.data,
            "images": {name: hashlib.sha256(content).hexdigest() for name, content in sorted(self.images.items())},
        }
        if self.footer_credit:
            manifest["footer_credit"] = self.footer_credit
        if self.number_pages:
            manifest["number_pages"] = True
        return manifest

    @property
    def render_hash(self) -> str:
        """Return the content address of this job."""
        canonical = json.dumps(
            {**self.manifest(), "markdown": self.markdown},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_render_hash(value: str) -> bool:
    """Return whether ``value`` is a well-formed render hash (and so a safe path segment)."""
    return bool(_HASH_PATTERN.fullmatch(value))


def _require_hash(render_hash: str) -> str:
    if not is_render_hash(render_hash):
        raise RenderSpoolError(f"Malformed render hash: {render_hash!r}")
    return render_hash


def _touch(path: Path) -> None:
    """Refresh ``path``'s mtime (best effort: a vanished file needs no refresh)."""
    with contextlib.suppress(OSError):
        os.utime(path)


def _mtime(path: Path) -> float | None:
    """Return ``path``'s mtime, or ``None`` when it is gone."""
    try:
        return path.stat().st_mtime
    except OSError:
        return None


@dataclass(frozen=True, slots=True)
class SpoolPruneResult:
    """What one :meth:`RenderSpool.prune` pass removed.

    Attributes:
        pdfs: Cached PDFs removed, each with its sidecar.
        jobs: Abandoned job directories and temporary leftovers removed.
    """

    pdfs: int = 0
    jobs: int = 0


@dataclass(frozen=True, slots=True)
class RenderSpool:
    """Paths and operations on one spool root."""

    root: Path

    @property
    def jobs_dir(self) -> Path:
        """Directory holding materialized job directories."""
        return self.root / "jobs"

    @property
    def cache_dir(self) -> Path:
        """Directory holding rendered PDFs."""
        return self.root / "cache"

    def job_dir(self, render_hash: str) -> Path:
        """Return the job directory for ``render_hash``."""
        return self.jobs_dir / _require_hash(render_hash)

    def pdf_path(self, render_hash: str) -> Path:
        """Return the cached PDF path for ``render_hash``."""
        return self.cache_dir / f"{_require_hash(render_hash)}{_PDF_SUFFIX}"

    def _sidecar_path(self, render_hash: str) -> Path:
        return self.cache_dir / f"{_require_hash(render_hash)}{_SIDECAR_SUFFIX}"

    def cached_pdf(self, render_hash: str) -> Path | None:
        """Return the cached PDF for ``render_hash`` when present and intact.

        A PDF whose sidecar is missing or disagrees with its bytes is treated
        as absent, so a torn publish is re-rendered rather than served. A hit
        refreshes the sidecar's mtime, which :meth:`prune` reads as last use.
        """
        pdf = self.pdf_path(render_hash)
        sidecar = self._sidecar_path(render_hash)
        try:
            expected = sidecar.read_text(encoding="ascii").strip()
            actual = hashlib.sha256(pdf.read_bytes()).hexdigest()
        except FileNotFoundError:
            return None
        if expected != actual:
            return None
        _touch(sidecar)
        return pdf

    def materialize(self, spec: RenderJobSpec) -> str:
        """Write ``spec`` as a job directory and return its render hash.

        Idempotent: an existing job directory or cached PDF for the same hash
        is left alone. The directory is built as a temporary sibling, flushed,
        and renamed into place, so the renderer never sees a partial job.

        Args:
            spec: The job to materialize.

        Returns:
            The job's render hash.
        """
        render_hash = spec.render_hash
        target = self.job_dir(render_hash)
        if target.is_dir():
            # Reused by a new request: restart its age so the prune never takes
            # a job somebody is waiting for.
            _touch(target)
            return render_hash
        if self.cached_pdf(render_hash) is not None:
            return render_hash

        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{render_hash}.", dir=self.jobs_dir))
        try:
            write_file_durably(
                staging / JOB_MANIFEST_NAME,
                json.dumps(spec.manifest(), ensure_ascii=False, sort_keys=True).encode("utf-8"),
            )
            write_file_durably(staging / JOB_MARKDOWN_NAME, spec.markdown.encode("utf-8"))
            if spec.images:
                (staging / JOB_IMAGE_DIR).mkdir()
                for name, content in spec.images.items():
                    write_file_durably(staging / JOB_IMAGE_DIR / name, content)
                fsync_directory(staging / JOB_IMAGE_DIR)
            fsync_directory(staging)
            try:
                os.rename(staging, target)
            except OSError:
                # A concurrent producer published the same content first.
                if not target.is_dir():
                    raise
                shutil.rmtree(staging, ignore_errors=True)
            fsync_directory(self.jobs_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return render_hash

    def load_job(self, render_hash: str) -> RenderJobSpec:
        """Read a materialized job back.

        Raises:
            RenderSpoolError: When the directory is missing or its manifest is
                unreadable or names an unknown template.
        """
        directory = self.job_dir(render_hash)
        try:
            manifest = json.loads((directory / JOB_MANIFEST_NAME).read_text(encoding="utf-8"))
            markdown = (directory / JOB_MARKDOWN_NAME).read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            raise RenderSpoolError(f"Render job {render_hash} is missing or unreadable") from exc
        try:
            template = RenderTemplate(manifest["template"])
            fields = {str(key): str(value) for key, value in dict(manifest.get("fields") or {}).items()}
            data = dict(manifest.get("data") or {})
            digests = {str(name): str(digest) for name, digest in dict(manifest.get("images") or {}).items()}
            footer_credit = str(manifest.get("footer_credit") or "")
            number_pages = manifest.get("number_pages") is True
        except (KeyError, TypeError, ValueError) as exc:
            raise RenderSpoolError(f"Render job {render_hash} has an invalid manifest") from exc
        images: dict[str, bytes] = {}
        for name, digest in digests.items():
            if not _IMAGE_NAME_PATTERN.fullmatch(name):
                raise RenderSpoolError(f"Render job {render_hash} names an invalid image {name!r}")
            try:
                content = (directory / JOB_IMAGE_DIR / name).read_bytes()
            except OSError as exc:
                raise RenderSpoolError(f"Render job {render_hash} is missing image {name}") from exc
            if hashlib.sha256(content).hexdigest() != digest:
                raise RenderSpoolError(f"Render job {render_hash} image {name} does not match its digest")
            images[name] = content
        return RenderJobSpec(
            template=template,
            markdown=markdown,
            fields=fields,
            data=data,
            images=images,
            footer_credit=footer_credit,
            number_pages=number_pages,
        )

    def publish_pdf(self, render_hash: str, content: bytes) -> Path:
        """Publish rendered bytes to the cache, sidecar last.

        The sidecar is what :meth:`cached_pdf` trusts, so it is written only
        after the PDF itself is durable.
        """
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        pdf = self.pdf_path(render_hash)
        write_file_durably(pdf, content)
        write_file_durably(self._sidecar_path(render_hash), hashlib.sha256(content).hexdigest().encode("ascii"))
        fsync_directory(self.cache_dir)
        return pdf

    def discard_job(self, render_hash: str) -> None:
        """Remove a consumed job directory (best effort)."""
        shutil.rmtree(self.job_dir(render_hash), ignore_errors=True)

    def prune(self, *, cache_max_age_seconds: float | None, now: float | None = None) -> SpoolPruneResult:
        """Delete cached PDFs nobody asked for lately and abandoned jobs.

        A cached PDF goes when its last use (its sidecar's mtime, or the PDF's
        own for a torn publish) is older than ``cache_max_age_seconds``. The
        sidecar is deleted first, so a concurrent reader sees the entry as
        absent and re-renders it instead of reading a half-deleted one. Job
        directories, staging directories, and temporary files go once older
        than :data:`STALE_JOB_AGE_SECONDS`. Several renderers may prune one
        spool at once: every deletion tolerates the entry already being gone.

        Args:
            cache_max_age_seconds: Maximum idle age of a cached PDF; ``None``
                keeps every cached PDF.
            now: Current epoch time; defaults to ``time.time()``.

        Returns:
            How many PDFs and job leftovers were removed.
        """
        now = time.time() if now is None else now
        stale_before = now - STALE_JOB_AGE_SECONDS
        pdfs = 0
        leftovers = self._prune_leftovers(self.jobs_dir, stale_before)
        leftovers += self._prune_leftovers(self.cache_dir, stale_before, hidden_only=True)
        if cache_max_age_seconds is not None:
            pdfs = self._prune_cache(now - cache_max_age_seconds)
        return SpoolPruneResult(pdfs=pdfs, jobs=leftovers)

    def _prune_cache(self, idle_before: float) -> int:
        try:
            names = [entry.name for entry in os.scandir(self.cache_dir)]
        except FileNotFoundError:
            return 0
        hashes = {
            name.removesuffix(_SIDECAR_SUFFIX).removesuffix(_PDF_SUFFIX)
            for name in names
            if name.endswith((_PDF_SUFFIX, _SIDECAR_SUFFIX))
        }
        removed = 0
        for render_hash in filter(is_render_hash, hashes):
            sidecar = self._sidecar_path(render_hash)
            last_used = _mtime(sidecar)
            if last_used is None:
                last_used = _mtime(self.pdf_path(render_hash))
            if last_used is None or last_used >= idle_before:
                continue
            sidecar.unlink(missing_ok=True)
            self.pdf_path(render_hash).unlink(missing_ok=True)
            removed += 1
        return removed

    @staticmethod
    def _prune_leftovers(directory: Path, stale_before: float, *, hidden_only: bool = False) -> int:
        try:
            entries = list(os.scandir(directory))
        except FileNotFoundError:
            return 0
        removed = 0
        for entry in entries:
            if hidden_only and not entry.name.startswith("."):
                continue
            mtime = _mtime(Path(entry.path))
            if mtime is None or mtime >= stale_before:
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                Path(entry.path).unlink(missing_ok=True)
            removed += 1
        return removed
