#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Archive fixtures shared by parser and upload-route regression tests."""

from __future__ import annotations

import io
import zipfile


def build_large_testcase_zip(size: int) -> bytes:
    """Build a compressible input without allocating its expanded size in memory."""
    buffer = io.BytesIO()
    chunk = b"x" * (1024 * 1024)
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        with archive.open("in/Large.in", "w") as member:
            full_chunks, remainder = divmod(size, len(chunk))
            for _ in range(full_chunks):
                member.write(chunk)
            member.write(chunk[:remainder])
        archive.writestr("out/Large.out", b"ok")
    return buffer.getvalue()
