#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PyPy artwork extraction and local icon resolution."""

from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from jinja2 import Environment, FileSystemLoader

from scripts.fetch_assets import devicon_language_names
from scripts.language_icon_assets import SVG_NAMESPACE, prepare_pypy_icon
from shared.language_icons import language_icon_path


@pytest.mark.parametrize(
    ("icon", "path"),
    [
        ("noca-pypy", "img/languages/pypy-original.svg"),
        ("devicon-python-plain-wordmark", "img/devicon/python-original.svg"),
        ("devicon-cplusplus-plain", "img/devicon/cplusplus-original.svg"),
    ],
)
def test_icon_paths(icon: str, path: str) -> None:
    """Resolve custom and existing icon classes without changing Devicon paths."""
    assert language_icon_path(icon) == path


def test_unknown_icon_class_falls_back_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    """A misconfigured icon class renders the Python icon but leaves a warning."""
    language_icon_path.cache_clear()
    with caplog.at_level("WARNING", logger="shared.language_icons"):
        assert language_icon_path("not-an-icon") == "img/devicon/python-original.svg"
        assert language_icon_path("not-an-icon") == "img/devicon/python-original.svg"
    assert [r.getMessage() for r in caplog.records].count(
        "Unrecognized language icon class 'not-an-icon'; falling back to the Python icon"
    ) == 1


def test_pypy_is_not_downloaded_from_devicon() -> None:
    """A clean asset fetch does not request a nonexistent Devicon icon."""
    assert "pypy" not in devicon_language_names()
    assert "python" in devicon_language_names()


def test_extract_pypy_symbol(tmp_path: Path) -> None:
    """Remove all four letter paths while preserving every snake path and gradient."""
    original = Path(__file__).parent / "fixtures" / "pypy-logo.svg"
    icon = tmp_path / "pypy.svg"
    icon.write_bytes(original.read_bytes())
    failures: list[str] = []
    prepare_pypy_icon(icon, failures)
    assert not failures
    before = ElementTree.parse(original).getroot()
    after = ElementTree.parse(icon).getroot()
    paths = f".//{{{SVG_NAMESPACE}}}path"
    expected = [path.attrib for path in before.findall(paths) if path.get("class") != "st7"]
    assert [path.attrib for path in after.findall(paths)] == expected
    assert after.get("viewBox") == "-1 -1 173 173"
    assert after.get("width") == after.get("height") == "173"
    gradients = f".//{{{SVG_NAMESPACE}}}linearGradient"
    assert len(after.findall(gradients)) == len(before.findall(gradients)) == 7


def test_changed_upstream_artwork_fails_the_build(tmp_path: Path) -> None:
    """Do not silently strip paths from a new upstream layout."""
    icon = tmp_path / "pypy.svg"
    icon.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    failures: list[str] = []
    prepare_pypy_icon(icon, failures)
    assert len(failures) == 1
    assert "checksum changed" in failures[0]


@pytest.mark.parametrize("macro_file", ["_contest_macros.html", "_contest_gateway_macros.html"])
def test_contest_cards_render_the_pypy_svg(macro_file: str) -> None:
    """Both contest card surfaces use the custom asset instead of a Devicon URL."""
    root = Path(__file__).parents[1]
    env = Environment(loader=FileSystemLoader(root / "web" / "template"), autoescape=True)
    env.globals["language_icon_path"] = language_icon_path
    env.globals["request"] = SimpleNamespace(url_for=lambda name, **kwargs: f"/{name}/{kwargs.get('path', '')}")
    contest = SimpleNamespace(
        contest_name="PyPy contest",
        login_slug="pypy",
        allowed_languages=[SimpleNamespace(icon="noca-pypy", name="PyPy")],
    )
    module = env.get_template(macro_file).module
    if macro_file == "_contest_macros.html":
        html = module.contest_tile(contest, caller=lambda: "")
    else:
        html = module.gateway_contest_card(contest, "open", "Open", "Starts", "Today", "2026-11-24")
    assert "/static_vendor/img/languages/pypy-original.svg" in html
    assert "img/devicon/pypy" not in html
