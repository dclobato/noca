#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validate the strategy and source declaration in ``problem.json``.

Split from :mod:`shared.services.problem_package.metadata` because the strategy
keys depend on the package version and on each other.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from shared.enumerations import ProblemValidatorType
from shared.services.problem_package.constants import (
    FORMAT_VERSION,
    LEGACY_FORMAT_VERSION,
    OUTPUT_CHECKER_FORMAT_VERSION,
)
from shared.services.problem_package.errors import PackageError
from shared.services.problem_package.model import ValidatorSpec


def written_format_version(validator_type: ProblemValidatorType) -> int:
    """Return the version an export of this strategy is stamped with.

    Use the current writer version, subject to the minimum version that
    supports the output-checker strategy.

    Args:
        validator_type: The exported problem's stored strategy.

    Returns:
        int: The ``format_version`` to write.
    """
    if validator_type is ProblemValidatorType.OUTPUT_CHECKER:
        return max(FORMAT_VERSION, OUTPUT_CHECKER_FORMAT_VERSION)
    return FORMAT_VERSION


def parse_validator_spec(value: Any) -> ValidatorSpec | None:
    """Validate the ``custom_validator`` object's shape.

    Raises:
        PackageError: If the value is not ``null`` or an object naming a
            language and a source file.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PackageError(f"problem.json: 'custom_validator' must be an object; got {value!r}.")
    language_id = value.get("language_id")
    source_file = value.get("source_file")
    if not isinstance(language_id, str) or not language_id.strip():
        raise PackageError("problem.json: 'custom_validator.language_id' is required.")
    if not isinstance(source_file, str) or not source_file.strip():
        raise PackageError("problem.json: 'custom_validator.source_file' is required.")
    return ValidatorSpec(language_id=language_id.strip(), source_file=source_file.strip())


def resolve_validator_type(
    meta: Mapping[str, Any],
    version: int,
    custom_validator: ValidatorSpec | None,
) -> ProblemValidatorType:
    """Resolve the package's validation strategy for its declared version.

    Version 1 predates the discriminator and can only be read one way: a package
    declaring a custom validator was interactive, and any other package was
    standard. A ``validator_type`` key in a version-1 package is **ignored**
    rather than rejected -- the parser tolerates unrecognized keys everywhere
    else, and the version the package claims is what decides how it is read. So
    ``checker`` is never inferred from an old package.

    Version 2 onwards states the strategy and must agree with what
    ``problem.json`` alone can see, so an inconsistent package fails before
    anything is persisted. Archive-member consistency is the reader's half of
    the rule. ``checker`` needs version 6.

    Args:
        meta: The decoded ``problem.json`` mapping.
        version: The already-validated format version.
        custom_validator: The parsed validator declaration, if any.

    Returns:
        ProblemValidatorType: The strategy the package describes.

    Raises:
        PackageError: On a missing, mistyped, unknown, or inconsistent value, and
            on ``checker`` in a package older than version 6.
    """
    if version == LEGACY_FORMAT_VERSION:
        return ProblemValidatorType.INTERACTIVE if custom_validator else ProblemValidatorType.STANDARD

    raw = meta.get("validator_type")
    if raw is None:
        raise PackageError(f"problem.json: 'validator_type' is required in format version {version}.")
    if not isinstance(raw, str):
        raise PackageError(f"problem.json: 'validator_type' must be a string; got {raw!r}.")
    try:
        strategy = ProblemValidatorType(raw.strip())
    except ValueError as exc:
        known = ", ".join(repr(member.value) for member in ProblemValidatorType)
        raise PackageError(f"problem.json: unknown 'validator_type' {raw!r}; expected one of {known}.") from exc

    # Refused centrally, before any ProblemPackage exists, so neither domain
    # importer implements the check and the two cannot diverge on it.
    if strategy is ProblemValidatorType.OUTPUT_CHECKER and version < OUTPUT_CHECKER_FORMAT_VERSION:
        raise PackageError(
            f"problem.json: 'validator_type' 'checker' requires format_version {OUTPUT_CHECKER_FORMAT_VERSION} "
            f"or later; this package declares version {version}."
        )
    if strategy is ProblemValidatorType.STANDARD and custom_validator is not None:
        raise PackageError(
            "problem.json: a 'standard' problem must declare 'custom_validator': null, "
            "but this package declares a validator source."
        )
    if strategy is not ProblemValidatorType.STANDARD and custom_validator is None:
        raise PackageError(
            f"problem.json: an {strategy.value!r} problem must declare a 'custom_validator', "
            "but this package declares none."
        )
    return strategy
