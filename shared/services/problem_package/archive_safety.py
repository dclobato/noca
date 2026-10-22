#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared ZIP safety checks, independent of payload discovery and pairing."""

from __future__ import annotations

import stat
import unicodedata
import zipfile

from shared.services.problem_package.constants import (
    MACOS_JUNK_NAMES,
    MACOS_JUNK_PREFIXES,
    MAX_ARCHIVE_MEMBERS,
    MAX_MEMBER_UNCOMPRESSED_BYTES,
    MAX_TOTAL_UNCOMPRESSED_BYTES,
    MAX_UPLOAD_BYTES,
)
from shared.services.problem_package.errors import WARN_MACOS_METADATA, PackageError, PackageWarning

_ALLOWED_COMPRESSION = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
_ENCRYPTED_FLAG = 0x1


def validate_archive(archive: zipfile.ZipFile) -> tuple[list[str], list[PackageWarning]]:
    """Validate every entry before reading payloads and return safe file names."""
    if archive.fp is not None:
        position = archive.fp.tell()
        archive.fp.seek(0, 2)
        size = archive.fp.tell()
        archive.fp.seek(position)
        if size > MAX_UPLOAD_BYTES:
            raise PackageError(f"Archive exceeds the compressed upload limit of {MAX_UPLOAD_BYTES} bytes.")
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_MEMBERS:
        raise PackageError(f"Archive holds {len(infos)} members; the limit is {MAX_ARCHIVE_MEMBERS}.")

    names: list[str] = []
    warnings: list[PackageWarning] = []
    seen_exact: set[str] = set()
    seen_normalized: dict[str, str] = {}
    total_uncompressed = 0
    dropped_junk = False

    for info in infos:
        name = info.filename
        _check_entry_safety(info)
        if info.is_dir():
            continue

        if name in seen_exact:
            raise PackageError(f"Archive contains duplicate member {name!r}.")
        seen_exact.add(name)
        normalized = unicodedata.normalize("NFC", name).casefold()
        if normalized in seen_normalized:
            raise PackageError(
                f"Archive contains members that collide case- or Unicode-insensitively: "
                f"{seen_normalized[normalized]!r} and {name!r}."
            )
        seen_normalized[normalized] = name

        if info.file_size > MAX_MEMBER_UNCOMPRESSED_BYTES:
            raise PackageError(
                f"Member {name!r} expands to {info.file_size} bytes; the per-member limit is "
                f"{MAX_MEMBER_UNCOMPRESSED_BYTES}."
            )
        total_uncompressed += info.file_size
        if total_uncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise PackageError(
                f"Archive expands to more than {MAX_TOTAL_UNCOMPRESSED_BYTES} bytes in total; refusing to extract it."
            )

        if _is_junk(name):
            dropped_junk = True
            continue
        names.append(name)

    if dropped_junk:
        warnings.append(
            PackageWarning(WARN_MACOS_METADATA, "macOS metadata entries (__MACOSX/, .DS_Store) were ignored.")
        )
    return names, warnings


def _check_entry_safety(info: zipfile.ZipInfo) -> None:
    """Reject an entry that must never be extracted.

    Raises:
        PackageError: On traversal, an absolute path, a backslash, duplicate
            separators, a symlink, encryption, or unsupported compression.
    """
    name = info.filename
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        raise PackageError(f"Archive member {name!r} uses an absolute path.")
    if "\\" in name:
        raise PackageError(f"Archive member {name!r} uses a backslash path separator.")
    if "//" in name:
        raise PackageError(f"Archive member {name!r} uses duplicate path separators.")
    if any(part in {".", ".."} for part in name.rstrip("/").split("/")):
        raise PackageError(f"Archive member {name!r} escapes the archive root.")
    if info.flag_bits & _ENCRYPTED_FLAG:
        raise PackageError(f"Archive member {name!r} is encrypted; encrypted packages are not supported.")
    if info.compress_type not in _ALLOWED_COMPRESSION:
        raise PackageError(f"Archive member {name!r} uses an unsupported compression method.")
    if info.create_system == 3 and stat.S_ISLNK(info.external_attr >> 16):
        raise PackageError(f"Archive member {name!r} is a symbolic link.")


def _is_junk(name: str) -> bool:
    """Return whether a member is macOS packaging metadata."""
    return name.startswith(MACOS_JUNK_PREFIXES) or name.rsplit("/", 1)[-1] in MACOS_JUNK_NAMES
