#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Drift guard for the hand-written description of the problem-package format.

The import pages render ``_partials/problem_package_format.html`` and the
canonical reference is ``docs/PROBLEM_PACKAGE_FORMAT.md``; both state the format
version and the ``problem.json`` keys by hand, and the architecture, service and
route documents repeat the version. These tests pin them to what the shared
subsystem actually writes, so a format bump cannot leave any of them behind.
"""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

from shared.services.problem_package import read_problem_package
from shared.services.problem_package.constants import (
    FORMAT_VERSION,
    SUPPORTED_FORMAT_VERSIONS,
)
from shared.services.problem_package.writer import build_package
from shared.services.sample_problem_package import build_sample_problem_package
from tests.shared._checker_package import checker_package_bytes
from tests.shared._template_coupling import REPO_ROOT, SHARED_TEMPLATE_ROOT

_PARTIAL = "_partials/problem_package_format.html"
_SPEC = REPO_ROOT / "docs" / "PROBLEM_PACKAGE_FORMAT.md"
_DOMAINS = ("arena", "contest")

# Phrasings that name the version this build *writes*, per document. Each must
# occur and capture ``FORMAT_VERSION``; mentions of older versions that are still
# read ("a version-1 package", "since version 2") are deliberately not matched.
_CURRENT_VERSION_CLAIMS: tuple[tuple[str, str], ...] = (
    ("docs/PROBLEM_PACKAGE_FORMAT.md", r"every\W+version-(\d+)\s+key"),
    ("docs/PROBLEM_PACKAGE_FORMAT.md", r"Only\s+version\s+(\d+)\s+is\s+written"),
    ("docs/PROBLEM_PACKAGE_FORMAT.md", r"version\s+(\d+)\s+cannot\s+express"),
    ("docs/ARCHITECTURE_SHARED.md", r"format\s+is\s+at\s+\*\*version\s+(\d+)\*\*"),
    ("docs/ARCHITECTURE_SHARED.md", r"writer uses version (\d+) for every package"),
    ("docs/ARCHITECTURE_WEB.md", r"full\s+version-(\d+)\s+package"),
    ("docs/SHARED_SERVICES.md", r"every\s+version-(\d+)\s+key"),
    ("web/docs/ROUTES.md", r"full\s+version-(\d+)\s+package"),
    ("web/docs/SERVICES.md", r"full\s+version-(\d+)\s+package"),
    ("web/docs/SERVICES.md", r"embedding\s+version-(\d+)\s+problem\s+packages"),
    ("web/docs/SERVICES.md", r"shared\s+version-(\d+)\s+package\s+writer"),
)


def _render(domain: str) -> str:
    """Render the format partial the way an import page does for ``domain``."""
    environment = Environment(loader=FileSystemLoader(SHARED_TEMPLATE_ROOT), autoescape=True)
    return environment.get_template(_PARTIAL).render(package_domain=domain)


def _exported_keys(tmp_path: Path) -> set[str]:
    """Return every ``problem.json`` key a full export writes, output checkers included.

    The sample package is standard, and the two ``checker``-only keys are written
    for an output-checker problem alone, so a checker export is added to the set.
    """
    archive = build_sample_problem_package(tmp_path / "sample.zip")
    with zipfile.ZipFile(archive) as package:
        keys = set(json.loads(package.read("problem.json")))
    source = tmp_path / "checker-in.zip"
    source.write_bytes(checker_package_bytes())
    with read_problem_package(source, staging_parent=tmp_path) as staged:
        written = build_package(staged.package, tmp_path / "checker-out.zip", profile="full")
    with zipfile.ZipFile(written) as package:
        return keys | set(json.loads(package.read("problem.json")))


@pytest.mark.parametrize("domain", _DOMAINS)
def test_partial_states_the_current_format_version(domain: str) -> None:
    """The import page names the version exports write and every version it reads."""
    rendered = _render(domain)
    accepted = [str(version) for version in SUPPORTED_FORMAT_VERSIONS]
    listed = f"{', '.join(accepted[:-1])} or {accepted[-1]}"

    assert f"<code>format_version: {FORMAT_VERSION}</code>" in rendered
    assert f"integer ({listed}; exports write {FORMAT_VERSION})" in rendered


def test_partial_documents_every_exported_key(tmp_path: Path) -> None:
    """Each ``problem.json`` key a full export writes has a row on some import page."""
    documented: set[str] = set()
    for domain in _DOMAINS:
        documented.update(re.findall(r"<td>\s*<code>(\w+)</code>\s*</td>", _render(domain)))

    assert _exported_keys(tmp_path) - documented == set()


def test_spec_states_the_current_format_version(tmp_path: Path) -> None:
    """The canonical reference names the current version and every exported key."""
    spec = _SPEC.read_text(encoding="utf-8")

    assert f"canonical reference for **format version {FORMAT_VERSION}**" in spec
    assert f"| `FORMAT_VERSION` | {FORMAT_VERSION} |" in spec
    assert {key for key in _exported_keys(tmp_path) if f"| `{key}` |" not in spec} == set()


@pytest.mark.parametrize(("document", "claim"), _CURRENT_VERSION_CLAIMS)
def test_documents_name_the_written_format_version(document: str, claim: str) -> None:
    """Every place a document names the version exports write names the current one."""
    stated = re.findall(claim, (REPO_ROOT / document).read_text(encoding="utf-8"))

    assert stated, f"{document} no longer states the format version as /{claim}/"
    assert set(stated) == {str(FORMAT_VERSION)}


@pytest.mark.parametrize("domain", _DOMAINS)
def test_partial_documents_v5_case_contract(domain: str) -> None:
    """Both import pages explain naming, version isolation, and sample failures."""
    rendered = _render(domain)
    for expected in (
        "in/0001.in",
        "out/0001.out",
        "test/",
        "tests/",
        "input/",
        "solution/",
        "Numeric keys sort first",
        "missing",
        "sample reference fails",
        "Versions 1–4 keep legacy rules",
    ):
        assert expected in rendered


@pytest.mark.parametrize("domain", _DOMAINS)
def test_partial_documents_limits_for_every_zip_upload(domain: str) -> None:
    """Package help distinguishes archive ceilings from the inline editing gate."""
    rendered = _render(domain)
    for expected in ("256 MiB compressed", "64 MiB per expanded file", "512 MiB expanded", "single-case replacement"):
        assert expected in rendered
