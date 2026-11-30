#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A ready-made version-6 output-checker package for importer and route tests.

Case 1 has a reference output, case 2 none, and case 3 an empty one. The package
carries a full ``sha256`` manifest, exactly as an export would.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

CHECKER_SOURCE = "import sys\nsys.exit(0)\n"
CHECKER_REFERENCE_SIZES = [2, None, 0]


def checker_package_bytes(title: str = "Checker") -> bytes:
    """Return the bytes of a valid version-6 checker package.

    Args:
        title: The problem title, so a test can find the imported row.

    Returns:
        bytes: The ZIP archive.
    """
    members = {
        "statement.md": f"# {title}\n\nAny valid answer.\n",
        "in/0001.in": "1 2\n",
        "out/0001.out": "3\n",
        "reference/0001.ref": "7\n",
        "in/0002.in": "2 2\n",
        "in/0003.in": "0 0\n",
        "reference/0003.ref": "",
        "validator/validator.py": CHECKER_SOURCE,
    }
    metadata = {
        "format_version": 6,
        "validator_type": "checker",
        "title": title,
        "sample_testcases": [1],
        "custom_validator": {"language_id": "python3", "source_file": "validator/validator.py"},
        "sha256": {name: hashlib.sha256(content.encode()).hexdigest() for name, content in members.items()},
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("problem.json", json.dumps(metadata))
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()
