#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The content-addressed render spool (#19, #269).

Contract: the hash covers the template, its fields, the Markdown, and the
template version; materializing is idempotent and round-trips; a cached PDF is
served only while its sidecar matches; malformed hashes never become paths;
the prune takes only what nobody asked for lately.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from shared.services import render_spool
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderSpoolError, RenderTemplate


def _spec(markdown: str = "# Title", **fields: str) -> RenderJobSpec:
    return RenderJobSpec(template=RenderTemplate.DOCUMENT, markdown=markdown, fields=fields)


def test_hash_changes_with_every_input(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _spec().render_hash
    assert _spec("# Other").render_hash != base
    assert _spec(title="x").render_hash != base
    assert RenderJobSpec(template=RenderTemplate.COVER, markdown="# Title").render_hash != base
    monkeypatch.setattr(render_spool, "RENDER_TEMPLATE_VERSION", "test-bump")
    assert _spec().render_hash != base


def test_hash_ignores_field_order() -> None:
    first = RenderJobSpec(RenderTemplate.COVER, fields={"a": "1", "b": "2"})
    second = RenderJobSpec(RenderTemplate.COVER, fields={"b": "2", "a": "1"})
    assert first.render_hash == second.render_hash


def test_materialize_round_trips_and_is_idempotent(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    spec = RenderJobSpec(RenderTemplate.COVER, markdown="Notes ç $x$", fields={"title": "Maratona"})

    render_hash = spool.materialize(spec)
    assert spool.materialize(spec) == render_hash
    assert spool.load_job(render_hash) == spec
    assert [path.name for path in spool.jobs_dir.iterdir()] == [render_hash]


def test_footer_round_trips_and_enters_the_hash_only_when_set(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    plain = _spec()
    footed = RenderJobSpec(RenderTemplate.DOCUMENT, markdown="# Title", footer_credit="Powered by X", number_pages=True)

    assert "footer_credit" not in plain.manifest() and "number_pages" not in plain.manifest()
    assert footed.render_hash != plain.render_hash
    assert spool.load_job(spool.materialize(footed)) == footed


def test_materialize_skips_a_cached_job(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    spec = _spec()
    spool.publish_pdf(spec.render_hash, b"%PDF-1.7 cached")

    spool.materialize(spec)

    assert not spool.jobs_dir.exists() or not any(spool.jobs_dir.iterdir())


def test_cached_pdf_requires_a_matching_sidecar(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    render_hash = _spec().render_hash
    assert spool.cached_pdf(render_hash) is None

    pdf = spool.publish_pdf(render_hash, b"%PDF-1.7 bytes")
    assert spool.cached_pdf(render_hash) == pdf

    pdf.write_bytes(b"%PDF-1.7 torn")
    assert spool.cached_pdf(render_hash) is None


def test_load_job_reports_a_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(RenderSpoolError):
        RenderSpool(tmp_path).load_job(_spec().render_hash)


def test_discard_job_removes_the_directory(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    render_hash = spool.materialize(_spec())
    spool.discard_job(render_hash)
    assert not spool.job_dir(render_hash).exists()


@pytest.mark.parametrize("bad", ["../etc", "ABC", "0" * 63, "g" * 64, ""])
def test_malformed_hashes_never_become_paths(tmp_path: Path, bad: str) -> None:
    spool = RenderSpool(tmp_path)
    assert not render_spool.is_render_hash(bad)
    with pytest.raises(RenderSpoolError):
        spool.job_dir(bad)
    with pytest.raises(RenderSpoolError):
        spool.pdf_path(bad)


def test_data_and_images_round_trip_and_enter_the_hash(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    spec = RenderJobSpec(
        RenderTemplate.PROBLEM, data={"samples": [{"input": "1\n"}]}, images={"figure.png": b"\x89PNG one"}
    )

    render_hash = spool.materialize(spec)

    assert spool.load_job(render_hash) == spec
    assert RenderJobSpec(RenderTemplate.PROBLEM, data={"samples": []}).render_hash != render_hash
    other_image = RenderJobSpec(RenderTemplate.PROBLEM, data=spec.data, images={"figure.png": b"\x89PNG two"})
    assert other_image.render_hash != render_hash


def test_a_tampered_image_is_rejected(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    render_hash = spool.materialize(RenderJobSpec(RenderTemplate.PROBLEM, images={"figure.png": b"original"}))
    (spool.job_dir(render_hash) / "img" / "figure.png").write_bytes(b"swapped")

    with pytest.raises(RenderSpoolError, match="does not match"):
        spool.load_job(render_hash)


@pytest.mark.parametrize("name", ["../x.png", "figure.svg", "Figure.png", "a/b.png", ".png"])
def test_unsafe_image_names_are_refused(name: str) -> None:
    with pytest.raises(RenderSpoolError):
        RenderJobSpec(RenderTemplate.PROBLEM, images={name: b"x"})


def _age(path: Path, seconds: float) -> None:
    """Backdate ``path``'s mtime by ``seconds``."""
    past = time.time() - seconds
    os.utime(path, (past, past))


def test_prune_removes_only_idle_cached_pdfs(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    idle, recent = _spec("# Idle").render_hash, _spec("# Recent").render_hash
    spool.publish_pdf(idle, b"%PDF-1.7 idle")
    spool.publish_pdf(recent, b"%PDF-1.7 recent")
    _age(spool.cache_dir / f"{idle}.pdf.sha256", 3 * 86400)

    result = spool.prune(cache_max_age_seconds=2 * 86400)

    assert result.pdfs == 1
    assert sorted(path.name for path in spool.cache_dir.iterdir()) == [f"{recent}.pdf", f"{recent}.pdf.sha256"]


def test_a_cache_hit_restarts_the_idle_clock(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    render_hash = _spec().render_hash
    spool.publish_pdf(render_hash, b"%PDF-1.7 bytes")
    _age(spool.cache_dir / f"{render_hash}.pdf.sha256", 3 * 86400)

    assert spool.cached_pdf(render_hash) is not None
    assert spool.prune(cache_max_age_seconds=2 * 86400).pdfs == 0
    assert spool.cached_pdf(render_hash) is not None


def test_prune_keeps_every_pdf_without_a_max_age(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    render_hash = _spec().render_hash
    spool.publish_pdf(render_hash, b"%PDF-1.7 bytes")
    _age(spool.cache_dir / f"{render_hash}.pdf.sha256", 3650 * 86400)

    assert spool.prune(cache_max_age_seconds=None).pdfs == 0
    assert spool.cached_pdf(render_hash) is not None


def test_prune_removes_an_idle_torn_publish(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    render_hash = _spec().render_hash
    spool.cache_dir.mkdir(parents=True)
    torn = spool.cache_dir / f"{render_hash}.pdf"
    torn.write_bytes(b"%PDF-1.7 no sidecar")
    _age(torn, 3 * 86400)

    assert spool.prune(cache_max_age_seconds=2 * 86400).pdfs == 1
    assert not torn.exists()


def test_prune_removes_abandoned_jobs_and_temporary_leftovers(tmp_path: Path) -> None:
    spool = RenderSpool(tmp_path)
    abandoned = spool.materialize(_spec("# Abandoned"))
    waiting = spool.materialize(_spec("# Waiting"))
    staging = spool.jobs_dir / f".{abandoned}.leftover"
    staging.mkdir()
    spool.cache_dir.mkdir(parents=True)
    temporary = spool.cache_dir / ".noca-write-x.pdf.tmp"
    temporary.write_bytes(b"partial")
    stale = render_spool.STALE_JOB_AGE_SECONDS + 60
    for path in (spool.job_dir(abandoned), spool.job_dir(waiting), staging, temporary):
        _age(path, stale)
    # A new request for the same content restarts the job's age.
    spool.materialize(_spec("# Waiting"))

    result = spool.prune(cache_max_age_seconds=None)

    assert result.jobs == 3
    assert [path.name for path in spool.jobs_dir.iterdir()] == [waiting]
    assert list(spool.cache_dir.iterdir()) == []


def test_prune_tolerates_a_missing_spool(tmp_path: Path) -> None:
    result = RenderSpool(tmp_path / "absent").prune(cache_max_age_seconds=60)
    assert (result.pdfs, result.jobs) == (0, 0)
