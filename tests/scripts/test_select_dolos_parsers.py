#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Check parser selection and rejection of incompatible upstream packages."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from containers.similarity.dolos.select_parsers import select_parsers


def _package(tmp_path: Path) -> tuple[Path, Path]:
    """Create an upstream-shaped package with one enabled and one unused parser."""
    package = tmp_path / "parsers"
    package.mkdir()
    for name in ("c_sharp", "bash"):
        (package / name).mkdir()
        (package / name / "binding.gyp").write_text("{}", encoding="utf-8")
    (package / "binding.gyp").write_text(
        json.dumps({"includes": ["c_sharp/binding.gyp", "bash/binding.gyp"]}), encoding="utf-8"
    )
    (package / "index.js").write_text(
        "const parsers = {};\n"
        'parsers["c-sharp"] = require("./build/Release/tree_sitter_c_sharp_binding");\n'
        'parsers["c-sharp"].nodeTypeInfo = require("./c_sharp/src/node-types.json");\n'
        'parsers.bash = require("./build/Release/tree_sitter_bash_binding");\n'
        'parsers.bash.nodeTypeInfo = require("./bash/src/node-types.json");\n',
        encoding="utf-8",
    )
    language_map = tmp_path / "languages.py"
    language_map.write_text('DOLOS_PARSER_BY_LANGUAGE_ID = {"c-sharp": "c-sharp"}\n', encoding="utf-8")
    return package, language_map


def test_unused_parsers_are_neither_compiled_nor_imported(tmp_path: Path) -> None:
    """The build and runtime loader use the same selection, including hyphenated names."""
    package, language_map = _package(tmp_path)
    select_parsers(package, language_map)
    assert json.loads((package / "binding.gyp").read_text())["includes"] == ["c_sharp/binding.gyp"]
    index = (package / "index.js").read_text()
    assert 'parsers["c-sharp"].nodeTypeInfo' in index
    assert "tree_sitter_c_sharp_binding" in index
    assert "convert(value)" in index
    assert "bash" not in index


@pytest.mark.parametrize("broken", ["declaration", "build_target", "language"])
def test_incompatible_packages_fail_before_changing_files(tmp_path: Path, broken: str) -> None:
    """Upgrades or newly enabled parsers cannot silently drop required bindings."""
    package, language_map = _package(tmp_path)
    if broken == "declaration":
        (package / "index.js").write_text("module.exports = {};\n", encoding="utf-8")
    elif broken == "build_target":
        (package / "c_sharp/binding.gyp").unlink()
    else:
        language_map.write_text('DOLOS_PARSER_BY_LANGUAGE_ID = {"swift": "swift"}\n', encoding="utf-8")
    paths = [package / "index.js", package / "binding.gyp"]
    before = [path.read_bytes() for path in paths]
    with pytest.raises(ValueError):
        select_parsers(package, language_map)
    assert [path.read_bytes() for path in paths] == before
