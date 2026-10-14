#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The image compiles and exports exactly the parsers enabled by the engine."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from similarity.engine import DOLOS_PARSER_BY_LANGUAGE_ID

pytestmark = pytest.mark.real_docker


def test_image_contains_only_enabled_native_parsers() -> None:
    """Load all exports and inspect the actual compiled modules without network access."""
    if os.environ.get("NOCA_RUN_REAL_DOCKER_TESTS") != "1":
        pytest.skip("Set NOCA_RUN_REAL_DOCKER_TESTS=1 to run real Docker integration tests")
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "node",
            os.environ.get("NOCA_SIMILARITY_IMAGE", "noca/similarity"),
            "-e",
            'const root = "/opt/dolos/node_modules/@dodona/dolos-parsers";'
            "console.log(JSON.stringify({exports: Object.keys(require(root)), "
            'bindings: require("fs").readdirSync(root + "/build/Release").filter(f => f.endsWith(".node"))}));',
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    actual = json.loads(completed.stdout)
    parsers = set(DOLOS_PARSER_BY_LANGUAGE_ID.values())
    assert set(actual["exports"]) == parsers
    assert set(actual["bindings"]) == {f"tree_sitter_{name.replace('-', '_')}_binding.node" for name in parsers}
