#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Streaming byte ceilings of Web's judgment-data upload routes.

Kept apart from ``web.main`` so the application module only registers them.
"""

from shared.services.multipart_file_size import MultipartFileSizeRule
from shared.services.testcase_reference_upload import (
    MAX_REFERENCE_UPLOAD_BYTES,
    REFERENCE_UPLOAD_FIELD,
    SAMPLE_OUTPUT_UPLOAD_FIELD,
)

#: Refuse an oversized output-checker reference while its body streams, so the
#: route never spools bytes it is going to reject anyway.
REFERENCE_UPLOAD_RULES: tuple[MultipartFileSizeRule, ...] = (
    MultipartFileSizeRule(
        path_pattern=r"^/c/[^/]+/admin/problems/[^/]+/judgment/test-cases/[^/]+/reference$",
        max_file_size=MAX_REFERENCE_UPLOAD_BYTES,
        label="Reference output",
        field_names=frozenset({REFERENCE_UPLOAD_FIELD}),
    ),
    MultipartFileSizeRule(
        path_pattern=r"^/c/[^/]+/admin/problems/[^/]+/test-cases/[^/]+/replace$",
        max_file_size=MAX_REFERENCE_UPLOAD_BYTES,
        label="Sample output",
        field_names=frozenset({SAMPLE_OUTPUT_UPLOAD_FIELD}),
    ),
)
