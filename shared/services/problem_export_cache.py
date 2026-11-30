#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""On-disk cache for the per-problem contestant-facing export ZIP.

``GET /c/{slug}/problems/{label}/export`` is reachable by every contest actor,
teams included, and building its package touches the problem's statement, image,
sample cases and interactions. Rebuilding that per request lets one team's loop
saturate the worker-thread pool during a live contest, so when
``NOCA_WEB_PUBLIC_PROBLEM_PACK_PATH`` is configured each problem's ZIP is built
once and reused.

The idiom is :mod:`web.services.problem_set_cache`'s, with two properties that
matter for mutable problems:

- the path is canonical per problem, overwritten in place. Keying the filename by
  generation instead would leave a new, never-collected file behind on every save;
- the sidecar records the SHA-256 of the ZIP it accompanies, the
  ``public_export_generation`` read under the problem lock, the package format
  version, ``excludes_checker_references``, and ``snapshot_provenance: true``
  (proving the archive was built from a locked snapshot rather than unlocked ORM
  state);
- a cached file is served only when opened first, its sidecar's recorded format
  version, provenance flag, and generation match the locked generation read for
  this request, and the SHA-256 computed over the **opened handle** matches the
  sidecar. The verified handle is rewound and returned as a :class:`PinnedFile`,
  so a concurrent ``os.replace`` cannot swap the bytes served after validation;
- publishing is atomic: the ZIP is built under a temporary name in the same
  directory, pinned with an open handle before ``os.replace`` publishes both the
  archive and its sidecar, and any failure removes every leftover without
  touching the cache;
- a per-artifact :class:`anyio.Lock` serializes concurrent builds, so a burst of
  requests costs one build per process.

Nothing in this module deletes a cache entry on its own. Removal is explicit:
:func:`discard_cached_export` is called when a problem is removed on its own and
when its contest is permanently removed, so an entry never outlives its row.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import BinaryIO

import anyio

from shared.services.pinned_file import PinnedFile
from shared.services.problem_package.constants import FORMAT_VERSION

#: Subdirectory of ``NOCA_WEB_PUBLIC_PROBLEM_PACK_PATH`` holding these archives.
#: A sibling of the whole-set archives that setting already stores, so the two
#: caches share one configured directory and one mount.
EXPORT_CACHE_SUBDIR = "problem-export"

_CHUNK_BYTES = 1024 * 1024

_build_locks: dict[str, anyio.Lock] = {}

#: Writes the archive to ``destination`` and optionally returns the locked
#: ``public_export_generation`` observed when snapshotting it.
type ExportBuilder = Callable[[Path], Awaitable[int | None]]


def export_cache_dir(pack_path: Path) -> Path:
    """Return the per-problem export cache directory under the configured root."""
    return pack_path / EXPORT_CACHE_SUBDIR


#: The public problem package -- the default artifact.
PUBLIC_PACKAGE_SUFFIX = "-public.zip"
#: Arena's sample-case archive, a second artifact of the same problem, cached
#: under its own key but invalidated by the same generation: everything that
#: changes a sample changes the public package too.
SAMPLE_CASES_SUFFIX = "-samples.zip"


def cached_export_path(cache_dir: Path, problem_id: str, *, suffix: str = PUBLIC_PACKAGE_SUFFIX) -> Path:
    """Return the cache location of one problem's artifact.

    Problem ids are 36-character UUIDs, so the name is filesystem-safe and carries
    no interior dot -- which is what keeps the sidecar's suffix replacement below
    unambiguous. ``suffix`` distinguishes artifacts of the same problem.
    """
    return cache_dir / f"{problem_id}{suffix}"


def _sidecar_path(archive_path: Path) -> Path:
    """Return the metadata sidecar accompanying a cached export."""
    return archive_path.with_suffix(".zip.sha256")


def _sha256_of_handle(handle: BinaryIO) -> str:
    """Hash an open binary handle from offset 0 in bounded chunks."""
    handle.seek(0)
    digest = hashlib.sha256()
    while chunk := handle.read(_CHUNK_BYTES):
        digest.update(chunk)
    return digest.hexdigest()


def _sha256_of(path: Path) -> str:
    """Hash a file in bounded chunks (an archive can be larger than RAM)."""
    with path.open("rb") as handle:
        return _sha256_of_handle(handle)


def _read_sidecar(archive_path: Path) -> tuple[str, int] | None:
    """Return the recorded ``(digest, generation)``, or ``None`` if unusable.

    Every malformed shape -- missing file, invalid JSON, wrong types, a digest of
    the wrong length, or a missing ``snapshot_provenance`` marker -- is treated
    as a miss, so a damaged or pre-snapshot entry rebuilds instead of being
    reused.
    """
    sidecar = _sidecar_path(archive_path)
    try:
        payload = json.loads(sidecar.read_text(encoding="ascii"))
    except OSError, ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if (
        payload.get("format_version") != FORMAT_VERSION
        or payload.get("excludes_checker_references") is not True
        or payload.get("snapshot_provenance") is not True
    ):
        return None
    digest = payload.get("sha256")
    generation = payload.get("generation")
    if not isinstance(digest, str) or len(digest) != 64:
        return None
    if not isinstance(generation, int) or isinstance(generation, bool):
        return None
    return digest, generation


def _open_verified_hit(archive_path: Path, generation: int, filename: str) -> PinnedFile | None:
    """Open ``archive_path`` and verify sidecar provenance, generation, and digest on that handle.

    Opening the archive *before* verifying its digest ensures the returned
    :class:`PinnedFile` pins the exact inode whose SHA-256 matched the sidecar.
    If a concurrent publish replaced the archive between opening and reading the
    sidecar, the digest check fails and this returns ``None`` (cache miss).
    """
    try:
        handle = archive_path.open("rb")
    except OSError:
        return None
    try:
        recorded = _read_sidecar(archive_path)
        if recorded is None:
            handle.close()
            return None
        recorded_digest, recorded_generation = recorded
        if recorded_generation != generation:
            handle.close()
            return None
        if _sha256_of_handle(handle) != recorded_digest:
            handle.close()
            return None
        handle.seek(0)
        size = os.fstat(handle.fileno()).st_size
        return PinnedFile(handle=handle, size=size, filename=filename)
    except BaseException:
        handle.close()
        raise


def _write_sidecar(temp_path: Path, generation: int, digest: str) -> None:
    """Write the built file's digest, generation, and provenance beside it."""
    payload = {
        "sha256": digest,
        "generation": generation,
        "format_version": FORMAT_VERSION,
        "excludes_checker_references": True,
        "snapshot_provenance": True,
    }
    _sidecar_path(temp_path).write_text(json.dumps(payload), encoding="ascii")


def _publish_and_pin(temp_path: Path, archive_path: Path, generation: int, filename: str) -> PinnedFile:
    """Hash, pin, write the sidecar, and atomically publish ``temp_path``.

    The handle is opened on ``temp_path`` *before* ``os.replace`` so the caller
    serves the exact inode just built even if another process immediately
    replaces ``archive_path``.
    """
    handle = temp_path.open("rb")
    try:
        digest = _sha256_of_handle(handle)
        handle.seek(0)
        size = os.fstat(handle.fileno()).st_size
        _write_sidecar(temp_path, generation, digest)
        os.replace(temp_path, archive_path)
        os.replace(_sidecar_path(temp_path), _sidecar_path(archive_path))
        return PinnedFile(handle=handle, size=size, filename=filename)
    except BaseException:
        handle.close()
        raise


def _cleanup_partial(temp_path: Path) -> None:
    """Remove a build's leftovers (a failed build never reaches the cache)."""
    temp_path.unlink(missing_ok=True)
    _sidecar_path(temp_path).unlink(missing_ok=True)


def _discard(archive_path: Path) -> None:
    """Remove a published export and its sidecar, if present."""
    archive_path.unlink(missing_ok=True)
    _sidecar_path(archive_path).unlink(missing_ok=True)


async def _build_and_publish(
    archive_path: Path,
    generation: int,
    build: ExportBuilder,
    filename: str,
) -> PinnedFile:
    """Build the export under a temporary sibling name, publish it, and return a pinned handle.

    The temporary file lives in the same directory as the final path, so the
    publish step is a same-filesystem rename and therefore atomic. A failed build
    removes every leftover; the cache never holds a partial archive.
    """
    await anyio.to_thread.run_sync(lambda: archive_path.parent.mkdir(parents=True, exist_ok=True))
    handle, temp_name = tempfile.mkstemp(
        suffix=".zip",
        prefix=f".{archive_path.name}.build-",
        dir=archive_path.parent,
    )
    os.close(handle)
    temp_path = Path(temp_name)
    try:
        built_generation = await build(temp_path)
        effective_generation = generation if built_generation is None else built_generation
        return await anyio.to_thread.run_sync(_publish_and_pin, temp_path, archive_path, effective_generation, filename)
    finally:
        await anyio.to_thread.run_sync(_cleanup_partial, temp_path)


async def discard_cached_export(cache_dir: Path, problem_id: str, *, suffix: str = PUBLIC_PACKAGE_SUFFIX) -> None:
    """Drop one problem's cached artifact and sidecar.

    Args:
        cache_dir: The per-problem export cache directory.
        problem_id: The problem whose entry to remove.
        suffix: Artifact suffix to discard.
    """
    await anyio.to_thread.run_sync(_discard, cached_export_path(cache_dir, problem_id, suffix=suffix))


async def ensure_cached_export(
    cache_dir: Path,
    problem_id: str,
    generation: int,
    build: ExportBuilder,
    *,
    suffix: str = PUBLIC_PACKAGE_SUFFIX,
    filename: str = "export.zip",
) -> PinnedFile:
    """Return a pinned handle to the problem's artifact, building and caching it when needed.

    Args:
        cache_dir: The per-problem export cache directory.
        problem_id: The problem being exported.
        generation: The problem row's ``public_export_generation`` read under the
            problem lock. A cached file recorded under a different value or
            without snapshot provenance is rebuilt in place.
        build: Writes the artifact to the path it is given and optionally returns
            the locked generation observed during snapshotting.
        suffix: Which of the problem's artifacts; each is cached under its own
            key and each records the same generation.
        filename: Download filename carried on the returned :class:`PinnedFile`.

    Returns:
        PinnedFile: Open, verified handle to the cached archive. The caller owns
        closing it (normally via :func:`shared.services.pinned_file.pinned_file_response`).
    """
    archive_path = cached_export_path(cache_dir, problem_id, suffix=suffix)
    if (pinned := await anyio.to_thread.run_sync(_open_verified_hit, archive_path, generation, filename)) is not None:
        return pinned

    # Keyed on the path, not the problem, so the two artifacts of one problem
    # never wait on each other's build.
    lock = _build_locks.setdefault(str(archive_path), anyio.Lock())
    async with lock:
        # Re-check inside the lock: a concurrent request may have built this
        # export while this one waited, and rebuilding would be pure waste.
        if (
            pinned := await anyio.to_thread.run_sync(_open_verified_hit, archive_path, generation, filename)
        ) is not None:
            return pinned
        return await _build_and_publish(archive_path, generation, build, filename)
