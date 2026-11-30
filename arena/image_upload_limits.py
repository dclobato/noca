#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena upload routes and their streaming byte ceilings.

Images, problem packages, and an output checker's single reference output.
"""

from shared.services.multipart_file_size import MultipartFileSizeRule
from shared.services.problem_image import MAX_PROBLEM_IMAGE_BYTES
from shared.services.problem_package import MAX_UPLOAD_BYTES
from shared.services.testcase_reference_upload import (
    MAX_REFERENCE_UPLOAD_BYTES,
    REFERENCE_UPLOAD_FIELD,
    SAMPLE_OUTPUT_UPLOAD_FIELD,
)

ARENA_LOGO_MAX_FILE_SIZE = 2 * 1024 * 1024


def arena_image_upload_rules(max_file_size: int) -> tuple[MultipartFileSizeRule, ...]:
    """Return fail-fast multipart rules for every Arena image-upload route."""
    return (
        MultipartFileSizeRule(
            path_pattern=r"^/auth/signup$",
            max_file_size=max_file_size,
            label="Profile photo",
            field_names=frozenset({"profile_photo", "foto_cropada"}),
        ),
        MultipartFileSizeRule(
            path_pattern=r"^/user/profile/photo$",
            max_file_size=max_file_size,
            label="Profile photo",
        ),
        MultipartFileSizeRule(
            path_pattern=r"^/admin/collections/[^/]+/logo$",
            max_file_size=ARENA_LOGO_MAX_FILE_SIZE,
            label="Collection logo",
        ),
        MultipartFileSizeRule(
            path_pattern=r"^/admin/affiliations/[^/]+/logo$",
            max_file_size=ARENA_LOGO_MAX_FILE_SIZE,
            label="Affiliation logo",
        ),
        MultipartFileSizeRule(
            path_pattern=r"^/admin/problems/new$",
            max_file_size=MAX_PROBLEM_IMAGE_BYTES,
            label="Problem image",
            field_names=frozenset({"image"}),
        ),
        MultipartFileSizeRule(
            path_pattern=r"^/admin/problems/[^/]+/edit$",
            max_file_size=MAX_PROBLEM_IMAGE_BYTES,
            label="Problem image",
            field_names=frozenset({"image"}),
        ),
        # Refuse an oversized package while its body streams, so the route never
        # spools bytes it is going to reject anyway.
        MultipartFileSizeRule(
            path_pattern=r"^/admin/problems/import$",
            max_file_size=MAX_UPLOAD_BYTES,
            label="Problem package",
            field_names=frozenset({"package"}),
        ),
        MultipartFileSizeRule(
            path_pattern=r"^/admin/problems/[^/]+/judgment/test-cases/[^/]+/reference$",
            max_file_size=MAX_REFERENCE_UPLOAD_BYTES,
            label="Reference output",
            field_names=frozenset({REFERENCE_UPLOAD_FIELD}),
        ),
        MultipartFileSizeRule(
            path_pattern=r"^/admin/problems/[^/]+/testcases/[^/]+/replace$",
            max_file_size=MAX_REFERENCE_UPLOAD_BYTES,
            label="Sample output",
            field_names=frozenset({SAMPLE_OUTPUT_UPLOAD_FIELD}),
        ),
    )
