#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Source identities and member indexes shared by discovery and pairing."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from shared.services.problem_package.constants import FORMAT_VERSION
from shared.services.problem_package.errors import PackageWarning

SourceKey = int | str


@dataclass(frozen=True, slots=True)
class TestCaseMemberIndex:
    """Unique members indexed by source identity, independently of local order."""

    inputs: dict[SourceKey, str]
    outputs: dict[SourceKey, str]
    explanations: dict[SourceKey, str]
    warnings: list[PackageWarning] = field(default_factory=list)
    format_version: int = FORMAT_VERSION
    references: dict[SourceKey, str] = field(default_factory=dict)


def numeric_key(key: SourceKey) -> str | None:
    """Return a canonical decimal identity without imposing integer digit limits."""
    raw = str(key)
    if re.fullmatch(r"[0-9]+", raw) and raw.strip("0"):
        return raw.lstrip("0")
    return None
