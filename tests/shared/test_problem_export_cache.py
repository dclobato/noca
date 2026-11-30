#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The on-disk cache behind the per-problem contestant package.

The cache serves a problem that is still being edited, so the interesting cases
are all about *not* serving a stale or damaged file: a superseded generation, a
digest that no longer matches, a missing ``snapshot_provenance`` marker, and a
sidecar that cannot be parsed must each rebuild rather than be trusted or raise.
Every hit and miss returns a verified :class:`PinnedFile` handle so a concurrent
replace cannot swap the archive being streamed.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest

from shared.services.pinned_file import PinnedFile
from shared.services.problem_export_cache import (
    EXPORT_CACHE_SUBDIR,
    cached_export_path,
    discard_cached_export,
    ensure_cached_export,
    export_cache_dir,
)
from shared.services.problem_package.constants import FORMAT_VERSION

PROBLEM_ID = "11111111-2222-3333-4444-555555555555"

pytestmark = pytest.mark.asyncio


def _sidecar(cache_dir: Path, problem_id: str = PROBLEM_ID) -> Path:
    """Return the sidecar accompanying one problem's cached archive."""
    return cached_export_path(cache_dir, problem_id).with_suffix(".zip.sha256")


def _read_and_close(pinned: PinnedFile) -> bytes:
    """Read the full pinned bytes and close the handle."""
    try:
        return pinned.handle.read()
    finally:
        pinned.close()


def _builder(payload: bytes, calls: list[bytes], *, generation: int | None = None):
    """Return a build callable recording every invocation."""

    async def build(destination: Path) -> int | None:
        calls.append(payload)
        await anyio.to_thread.run_sync(destination.write_bytes, payload)
        return generation

    return build


async def test_the_cache_directory_is_a_subdirectory_of_the_configured_root(tmp_path: Path) -> None:
    """One configured setting backs both package caches, kept apart by name."""
    assert export_cache_dir(tmp_path) == tmp_path / EXPORT_CACHE_SUBDIR


async def test_the_first_request_builds_and_the_second_is_served_from_disk(tmp_path: Path) -> None:
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)

    first = await ensure_cached_export(cache_dir, PROBLEM_ID, 3, _builder(b"package-v3", calls))
    second = await ensure_cached_export(cache_dir, PROBLEM_ID, 3, _builder(b"package-v3", calls))

    assert _read_and_close(first) == b"package-v3"
    assert _read_and_close(second) == b"package-v3"
    assert len(calls) == 1


async def test_a_newer_generation_rebuilds_in_place(tmp_path: Path) -> None:
    """The whole point of the counter: an edited problem stops being cached."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"old", calls)))

    pinned = await ensure_cached_export(cache_dir, PROBLEM_ID, 2, _builder(b"new", calls))

    assert _read_and_close(pinned) == b"new"
    assert len(calls) == 2
    archives = sorted(p.name for p in cache_dir.iterdir())
    assert archives == [f"{PROBLEM_ID}-public.zip", f"{PROBLEM_ID}-public.zip.sha256"]
    sidecar = json.loads(_sidecar(cache_dir).read_text())
    assert sidecar["generation"] == 2
    assert sidecar["snapshot_provenance"] is True


@pytest.mark.parametrize("generation", [0, 1, 2**31, 2**63 - 1])
async def test_the_full_bigint_range_round_trips_through_the_sidecar(tmp_path: Path, generation: int) -> None:
    """The sidecar must represent anything the column can hold, exactly."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)

    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, generation, _builder(b"payload", calls)))
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, generation, _builder(b"payload", calls)))

    assert json.loads(_sidecar(cache_dir).read_text())["generation"] == generation
    assert len(calls) == 1


async def test_an_out_of_range_generation_is_a_miss(tmp_path: Path) -> None:
    """A generation outside the column's range rebuilds rather than being trusted."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"stale", calls)))

    for tampered in (-1, 2**63, 10**40):
        payload = json.loads(_sidecar(cache_dir).read_text())
        payload["generation"] = tampered
        _sidecar(cache_dir).write_text(json.dumps(payload), encoding="ascii")

        pinned = await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"fresh", calls))

        assert _read_and_close(pinned) == b"fresh"
        assert json.loads(_sidecar(cache_dir).read_text())["generation"] == 1


async def test_the_digest_proves_integrity_not_freshness(tmp_path: Path) -> None:
    """A stale archive re-labelled with the current generation and provenance is served."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"stale", calls)))

    payload = json.loads(_sidecar(cache_dir).read_text())
    payload["generation"] = 2
    _sidecar(cache_dir).write_text(json.dumps(payload), encoding="ascii")

    pinned = await ensure_cached_export(cache_dir, PROBLEM_ID, 2, _builder(b"fresh", calls))

    assert _read_and_close(pinned) == b"stale"
    assert len(calls) == 1


async def test_a_corrupted_archive_is_rebuilt_rather_than_served(tmp_path: Path) -> None:
    """The digest is what stops a damaged file reaching a contestant."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"intact", calls)))
    cached_export_path(cache_dir, PROBLEM_ID).write_bytes(b"truncated")

    rebuilt = await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"intact", calls))

    assert _read_and_close(rebuilt) == b"intact"
    assert len(calls) == 2


@pytest.mark.parametrize(
    "content",
    [
        "not json at all",
        json.dumps([1, 2, 3]),
        json.dumps({"sha256": "short", "generation": 1}),
        json.dumps({"sha256": "a" * 64}),
        json.dumps({"sha256": "a" * 64, "generation": "1"}),
        json.dumps({"sha256": "a" * 64, "generation": True}),
    ],
)
async def test_an_unusable_sidecar_is_a_miss_not_a_failure(tmp_path: Path, content: str) -> None:
    """Every malformed shape rebuilds; none of them raises at request time."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"payload", calls)))
    _sidecar(cache_dir).write_text(content, encoding="ascii")

    pinned = await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"payload", calls))

    assert _read_and_close(pinned) == b"payload"
    assert len(calls) == 2


async def test_a_missing_sidecar_is_a_miss(tmp_path: Path) -> None:
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"payload", calls)))
    _sidecar(cache_dir).unlink()

    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"payload", calls)))

    assert len(calls) == 2


async def test_a_failed_build_publishes_nothing_and_leaves_no_debris(tmp_path: Path) -> None:
    """A partial archive must never become the published one."""
    cache_dir = export_cache_dir(tmp_path)

    async def failing(destination: Path) -> None:
        destination.write_bytes(b"half a zip")
        raise RuntimeError("build failed")

    with pytest.raises(RuntimeError, match="build failed"):
        await ensure_cached_export(cache_dir, PROBLEM_ID, 1, failing)

    assert not cached_export_path(cache_dir, PROBLEM_ID).exists()
    assert not _sidecar(cache_dir).exists()
    assert sorted(cache_dir.iterdir()) == []


async def test_a_failed_rebuild_does_not_destroy_the_published_archive(tmp_path: Path) -> None:
    """Publishing by rename is what makes a failed rebuild harmless."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"good", calls)))

    async def failing(destination: Path) -> None:
        raise RuntimeError("rebuild failed")

    with pytest.raises(RuntimeError, match="rebuild failed"):
        await ensure_cached_export(cache_dir, PROBLEM_ID, 2, failing)

    assert cached_export_path(cache_dir, PROBLEM_ID).read_bytes() == b"good"
    assert json.loads(_sidecar(cache_dir).read_text())["generation"] == 1


async def test_concurrent_first_hits_build_once(tmp_path: Path) -> None:
    """The per-problem lock is what keeps a burst from costing many builds."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    results: list[bytes] = []

    async def slow(destination: Path) -> None:
        calls.append(b"x")
        await anyio.sleep(0.01)
        await anyio.to_thread.run_sync(destination.write_bytes, b"payload")

    async def worker() -> None:
        pinned = await ensure_cached_export(cache_dir, PROBLEM_ID, 1, slow)
        results.append(_read_and_close(pinned))

    async with anyio.create_task_group() as group:
        for _ in range(5):
            group.start_soon(worker)

    assert len(calls) == 1
    assert results == [b"payload"] * 5
    assert cached_export_path(cache_dir, PROBLEM_ID).read_bytes() == b"payload"


async def test_two_problems_do_not_share_an_entry(tmp_path: Path) -> None:
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    other = "99999999-8888-7777-6666-555555555555"

    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"first", calls)))
    _read_and_close(await ensure_cached_export(cache_dir, other, 1, _builder(b"second", calls)))

    assert cached_export_path(cache_dir, PROBLEM_ID).read_bytes() == b"first"
    assert cached_export_path(cache_dir, other).read_bytes() == b"second"


async def test_discard_removes_both_files_and_is_idempotent(tmp_path: Path) -> None:
    """Removal must leave nothing behind, and must not fail on a cold cache."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"payload", calls)))

    await discard_cached_export(cache_dir, PROBLEM_ID)

    assert not cached_export_path(cache_dir, PROBLEM_ID).exists()
    assert not _sidecar(cache_dir).exists()
    await discard_cached_export(cache_dir, PROBLEM_ID)
    await discard_cached_export(export_cache_dir(tmp_path / "never-used"), PROBLEM_ID)


@pytest.mark.parametrize("version", [None, FORMAT_VERSION - 1])
async def test_package_format_change_invalidates_export_cache(tmp_path: Path, version: int | None) -> None:
    """A current problem generation does not make a pre-v5 archive current."""
    calls: list[bytes] = []
    cache_dir = export_cache_dir(tmp_path)
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"old", calls)))
    payload = json.loads(_sidecar(cache_dir).read_text())
    if version is None:
        payload.pop("format_version")
    else:
        payload["format_version"] = version
    _sidecar(cache_dir).write_text(json.dumps(payload), encoding="ascii")
    rebuilt = await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"new", calls))
    assert _read_and_close(rebuilt) == b"new"
    assert len(calls) == 2


@pytest.mark.parametrize("missing_key", ["excludes_checker_references", "snapshot_provenance"])
async def test_an_old_digest_valid_public_export_is_replaced(tmp_path: Path, missing_key: str) -> None:
    """An old sidecar without snapshot provenance or checker exclusion is rebuilt at the same generation."""
    cache = export_cache_dir(tmp_path)
    calls: list[bytes] = []
    _read_and_close(await ensure_cached_export(cache, PROBLEM_ID, 1, _builder(b"legacy artifact", calls)))
    sidecar = _sidecar(cache)
    payload = json.loads(sidecar.read_text(encoding="ascii"))
    del payload[missing_key]
    sidecar.write_text(json.dumps(payload), encoding="ascii")

    rebuilt = await ensure_cached_export(cache, PROBLEM_ID, 1, _builder(b"public artifact", calls))

    assert _read_and_close(rebuilt) == b"public artifact"
    assert calls == [b"legacy artifact", b"public artifact"]


async def test_pinned_cache_hit_keeps_serving_verified_bytes_after_concurrent_overwrite(tmp_path: Path) -> None:
    """Pinning the opened inode prevents a concurrent publish from mutating a hit in flight."""
    cache_dir = export_cache_dir(tmp_path)
    calls: list[bytes] = []
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"gen-1-public", calls)))

    hit = await ensure_cached_export(cache_dir, PROBLEM_ID, 1, _builder(b"unused", calls))
    # Overwrite the canonical cache path with generation 2 before reading `hit`.
    _read_and_close(await ensure_cached_export(cache_dir, PROBLEM_ID, 2, _builder(b"gen-2-public", calls)))

    assert _read_and_close(hit) == b"gen-1-public"
    assert cached_export_path(cache_dir, PROBLEM_ID).read_bytes() == b"gen-2-public"
