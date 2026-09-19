#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Author-facing advisories for expected outputs that reach judge limits."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ResolvedOutputLimit:
    """One language's resolved output limit.

    ``language`` is ``None`` for the problem fallback. Callers must resolve
    inherited language limits before constructing this record.
    """

    language: str | None
    bytes: int


@dataclass(frozen=True, slots=True)
class OutputLimitAdvisory:
    """One non-fatal warning suitable for showing to a problem author."""

    message: str


def output_limit_advisories(
    output_sizes: Sequence[int | None],
    limits: Iterable[ResolvedOutputLimit],
    *,
    global_ceiling_bytes: int,
    interactive: bool,
) -> tuple[OutputLimitAdvisory, ...]:
    """Compare normalized expected-output sizes with effective judge limits.

    Equality warns because the judge reports OLE when emitted output reaches
    the effective limit. The suggested limit adds deterministic 25 percent
    headroom and rounds upward to a power of two; it is an authoring heuristic,
    not a guarantee against every possible newline conversion.

    Args:
        output_sizes: Normalized output byte sizes, with ``None`` for legacy
            rows whose size metadata is unknown.
        limits: The problem fallback and resolved per-language limits.
        global_ceiling_bytes: The hard stdout ceiling enforced by the judge.
        interactive: Whether output files are irrelevant to this problem.

    Returns:
        tuple[OutputLimitAdvisory, ...]: Warnings in stable display order.
    """
    if interactive or not output_sizes:
        return ()

    known = [size for size in output_sizes if size is not None]
    unknown_count = len(output_sizes) - len(known)
    advisories: list[OutputLimitAdvisory] = []
    if unknown_count:
        noun = "test case has" if unknown_count == 1 else "test cases have"
        advisories.append(
            OutputLimitAdvisory(
                f"{unknown_count} {noun} unknown expected-output size metadata; "
                "save or replace those cases to verify their output limits."
            )
        )
    if not known:
        return tuple(advisories)

    largest = max(known)
    grouped: dict[int, list[str]] = defaultdict(list)
    has_fallback: set[int] = set()
    for limit in limits:
        if limit.language is None:
            has_fallback.add(limit.bytes)
        else:
            grouped[limit.bytes].append(limit.language)
    for limit_bytes in has_fallback:
        grouped.setdefault(limit_bytes, [])

    for configured_bytes in sorted(grouped):
        effective_bytes = min(configured_bytes, global_ceiling_bytes)
        if largest < effective_bytes:
            continue
        scope = _scope(grouped[configured_bytes], configured_bytes in has_fallback)
        advisories.append(
            OutputLimitAdvisory(
                _mismatch_message(
                    scope=scope,
                    largest=largest,
                    configured=configured_bytes,
                    ceiling=global_ceiling_bytes,
                )
            )
        )
    return tuple(advisories)


def _scope(languages: list[str], includes_fallback: bool) -> str:
    """Describe all configurations that resolve to one output limit."""
    parts: list[str] = []
    if includes_fallback:
        parts.append("the problem default")
    if languages:
        parts.append("language " + ", ".join(sorted(languages)))
    return " and ".join(parts)


def _mismatch_message(*, scope: str, largest: int, configured: int, ceiling: int) -> str:
    """Build one deterministic mismatch message."""
    minimum = largest + 1
    preferred = _next_power_of_two((minimum * 5 + 3) // 4)
    prefix = (
        f"The largest expected output is {_format_bytes(largest)}, which reaches the effective "
        f"output limit of {_format_bytes(min(configured, ceiling))} for {scope}. A correct solution "
        "that emits the full expected output may receive OLE."
    )
    if largest >= ceiling:
        return (
            f"{prefix} The expected output reaches the global judge ceiling of {_format_bytes(ceiling)}; "
            "raise NOCA_JUDGE_OUTPUT_LIMIT_BYTES before increasing the problem limit."
        )
    if preferred > ceiling:
        return (
            f"{prefix} Set at least {_format_bytes(minimum)}. The preferred 25% headroom would be "
            f"{_format_bytes(preferred)}, above the global ceiling of {_format_bytes(ceiling)}."
        )
    return f"{prefix} Consider at least {_format_bytes(preferred)} (25% headroom, rounded up)."


def _next_power_of_two(value: int) -> int:
    """Return the smallest power of two greater than or equal to ``value``."""
    return 1 << (value - 1).bit_length()


def _format_bytes(value: int) -> str:
    """Format bytes exactly, followed by a deterministic binary unit."""
    if value >= 1024 * 1024:
        unit = f"{value / (1024 * 1024):.2f} MiB"
    elif value >= 1024:
        unit = f"{value / 1024:.2f} KiB"
    else:
        return f"{value} bytes"
    return f"{value} bytes ({unit})"
