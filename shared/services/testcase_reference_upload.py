#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validating an output checker's reference output as the editor receives it.

A checker reference is opaque to NOCA -- the checker reads it, nothing compares
it byte for byte -- and authors can inspect it on the edit page. The editor keeps it as text:

* strict UTF-8, exactly as archive members already are;
* no NUL byte, even though NUL is valid UTF-8. A file holding one is binary for
  every practical purpose (previews, downloads, diffs), and accepting it would store an unreadable reference;
* line endings normalized to LF, as every stored test-case file is.

These rules apply to what the **problem editor** stages: the single reference
upload and every ZIP path of the judgment-data pages, through
:func:`shared.services.problem_editor_save.stage_test_cases`. Package import and
contest backup restore keep their own format readers' rules: they reproduce
data that was already accepted, and refusing it there would make a package or a
backup impossible to bring back.
"""

from __future__ import annotations

import anyio
from fastapi import UploadFile

from shared.services.problem_save_errors import PendingOpsError
from shared.tc_zip import normalize_testcase_bytes

#: Largest reference output accepted by the single-file upload, in bytes. The
#: multipart middleware enforces it while streaming; this read repeats the bound
#: so a route reached without the middleware still cannot buffer more.
MAX_REFERENCE_UPLOAD_BYTES = 64 * 1024 * 1024

#: Multipart field name of the single reference upload, shared by both modules'
#: routes, templates and upload-limit rules.
REFERENCE_UPLOAD_FIELD = "reference_file"
SAMPLE_OUTPUT_UPLOAD_FIELD = "sample_output_file"


def require_testcase_text(data: bytes, name: str) -> None:
    """Require plain UTF-8 text without NUL bytes.

    Args:
        data: The file bytes, before or after line-ending normalization.
        name: How the error names the file to the author.

    Raises:
        PendingOpsError: If the bytes are not valid UTF-8, or hold a NUL byte.
    """
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PendingOpsError(f"{name} is not valid UTF-8 text.") from exc
    if b"\x00" in data:
        raise PendingOpsError(f"{name} contains a NUL byte.")


async def read_reference_upload(upload: UploadFile) -> bytes:
    """Read and validate one uploaded reference output.

    An empty file is a valid, present, empty reference.

    Args:
        upload: The multipart file.

    Returns:
        bytes: The normalized (LF-only) reference bytes.

    Raises:
        PendingOpsError: If the file is too large, is not UTF-8 text, or holds a
            NUL byte.

    Staging applies the same text rule to every reference it writes; checking
    here as well refuses a bad upload before the route waits for the problem
    lock or stages a copy of the problem's files.
    """
    data = await upload.read(MAX_REFERENCE_UPLOAD_BYTES + 1)
    if len(data) > MAX_REFERENCE_UPLOAD_BYTES:
        raise PendingOpsError(f"The reference output exceeds {MAX_REFERENCE_UPLOAD_BYTES // (1024 * 1024)} MiB.")
    return await anyio.to_thread.run_sync(_validated, data)


async def read_sample_output_upload(upload: UploadFile) -> bytes:
    """Read one bounded sample output; staging validates the text."""
    data = await upload.read(MAX_REFERENCE_UPLOAD_BYTES + 1)
    if len(data) > MAX_REFERENCE_UPLOAD_BYTES:
        raise PendingOpsError(f"The sample output exceeds {MAX_REFERENCE_UPLOAD_BYTES // (1024 * 1024)} MiB.")
    return data


def _validated(data: bytes) -> bytes:
    """Apply the text rule to ``data`` and return it LF-normalized."""
    require_testcase_text(data, "The reference output")
    return normalize_testcase_bytes(data)
