#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Restrict the pinned Dolos parser package to NOCA's enabled engine parsers."""

from __future__ import annotations

import json
import re
import runpy
import sys
from pathlib import Path


def select_parsers(package_dir: Path, language_map: Path) -> None:
    """Filter native build targets and eager imports using the engine language map.

    Args:
        package_dir: Installed @dodona/dolos-parsers package directory.
        language_map: Standalone engine languages.py, which needs no dependencies.

    Raises:
        ValueError: The pinned package lacks an enabled parser or its expected layout.
    """
    enabled = set(runpy.run_path(str(language_map))["DOLOS_PARSER_BY_LANGUAGE_ID"].values())
    index_path = package_dir / "index.js"
    binding_path = package_dir / "binding.gyp"
    binding = json.loads(binding_path.read_text(encoding="utf-8"))
    # Preserve upstream binding expressions and node metadata, including parsers
    # that export a named grammar. Refuse an unfamiliar layout on an upgrade.
    pattern = re.compile(
        r'^parsers(?P<key>\.\w+|\["[^"]+"\]) = '
        r'(?P<binding>require\("\./build/Release/(?P<module>tree_sitter_\w+_binding)"\)(?:\.\w+)?);\n'
        r'parsers(?P=key)\.nodeTypeInfo = (?P<metadata>require\("[^"]+"\));$',
        re.MULTILINE,
    )
    declarations: dict[str, re.Match[str]] = {}
    for match in pattern.finditer(index_path.read_text(encoding="utf-8")):
        key = match["key"]
        name = key[1:] if key.startswith(".") else json.loads(key[1:-1])
        declarations[name] = match
    missing = enabled - declarations.keys()
    if not enabled or missing:
        raise ValueError(f"Unsupported Dolos parser declarations: {sorted(missing)}")

    includes = []
    lines = ["// Generated from NOCA's engine language map at image build time.", "const parsers = {};"]
    for name in sorted(enabled):
        declaration = declarations[name]
        grammar = declaration["module"].removeprefix("tree_sitter_").removesuffix("_binding")
        include = f"{grammar}/binding.gyp"
        if include not in binding["includes"] or not (package_dir / include).is_file():
            raise ValueError(f"Missing native build target for Dolos parser {name}")
        includes.append(include)
        lines.append(declaration[0])
    lines.extend(
        [
            'const convert = require("tree-sitter-compat").convertLanguage;',
            "for (const [key, value] of Object.entries(parsers)) {",
            "  module.exports[key] = convert(value);",
            "}",
        ]
    )
    binding["includes"] = includes
    binding_path.write_text(json.dumps(binding, indent=2) + "\n", encoding="utf-8")
    index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Selected Dolos parsers: {', '.join(sorted(enabled))}")


if __name__ == "__main__":
    select_parsers(Path(sys.argv[1]), Path(sys.argv[2]))
