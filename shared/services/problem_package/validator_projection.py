#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Move a problem's validator between its database row and a package.

Both domain importers and exporters ask this module, so Contest and Arena
cannot disagree about which revision an export ships or how an imported source
is staged. The row is any :class:`~shared.services.custom_validator.ValidatorRecord`;
the module runs no query.
"""

from __future__ import annotations

from shared.enumerations import ProblemValidatorType
from shared.services.custom_validator import (
    PackagedValidator,
    ValidatorRecord,
    current_validator_source,
    stage_candidate,
)
from shared.services.problem_package.errors import PackageError
from shared.services.problem_package.model import ProblemPackage


def project_validator(
    validator_type: ProblemValidatorType,
    record: ValidatorRecord | None,
) -> PackagedValidator | None:
    """Return the source a full export of this problem carries.

    The stored strategy decides, never the row's existence: a ``standard``
    problem carrying a stale row exports no source. An interactive problem
    exports its current source, as before. An output checker exports the
    active revision when one exists, otherwise its candidate.

    Args:
        validator_type: The problem's stored strategy.
        record: The problem's validator row, if any.

    Returns:
        PackagedValidator | None: The source, if configured.
    """
    if record is None or validator_type is ProblemValidatorType.STANDARD:
        return None
    if validator_type is ProblemValidatorType.INTERACTIVE:
        source = current_validator_source(record)
        return PackagedValidator(source.language_id, source.source) if source is not None else None
    if record.active_source is not None and record.active_language_id is not None:
        return PackagedValidator(record.active_language_id, record.active_source)
    if record.candidate_source is not None and record.candidate_language_id is not None:
        return PackagedValidator(record.candidate_language_id, record.candidate_source)
    return None


def stage_packaged_validator(record: ValidatorRecord, package: ProblemPackage) -> str:
    """Stage an imported package's validator as a ``PENDING`` candidate.

    Args:
        record: A fresh validator row for the imported problem.
        package: The validated package; it must carry a validator.

    Returns:
        str: The candidate's token, for the route to enqueue after the commit.

    Raises:
        PackageError: If the package has no validator.
    """
    packaged = package.validator
    if packaged is None:
        raise PackageError("The package declares no validator source to stage.")
    return stage_candidate(record, language_id=packaged.language_id, source=packaged.source)
