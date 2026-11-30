#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""DTOs and constants for the full contest backup/restore feature."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

#: Backup ZIP format version. Bump on any breaking layout change.
FORMAT_VERSION = 10

#: Every archive version this server restores.
#:
#: Normally this is the current version alone. Strict row validation compares an
#: archived row against the *live* table, so an earlier version needs its own set
#: of columns-it-predates plus an inference rule for what those columns would
#: have held -- one rule per version per column, each a place for the integrity
#: check and the restorer to disagree and admit an archive that validates as one
#: thing and restores as another. Dropping those rules removed that whole class
#: of bug along with the archives that needed them.
#:
#: Version 7 is admitted as a deliberate exception, because it does not reopen
#: that class. Version 8 changed no columns at all: it changed what one existing
#: value *means*, from a time budget shared by a test case's repetitions to the
#: limit for one of them. Row validation is therefore identical for 7 and 8, and
#: the only difference is a single arithmetic conversion applied on restore. The
#: alternative was making every backup taken before the upgrade unrestorable,
#: which is far more destructive than the rule this exception costs.
#:
#: Versions 7 and 8 stay admitted after version 9 added ``tasks.auto_concluded``
#: and nullable rejudge request metadata, for the same reason. Neither needs
#: inference for an older archive: the task reaper never recorded the flag, so
#: every archived task restores as ``false`` (the column's server default), and
#: earlier audits carry no recoverable request identity, so those columns
#: restore as NULL. Only the row checks differ, by treating these columns as
#: optional below version 9. Global actors and batches are deliberately not
#: relinked on restore.
SUPPORTED_FORMAT_VERSIONS: tuple[int, ...] = tuple(dict.fromkeys((7, 8, 9, FORMAT_VERSION)))

#: First archive version containing explicit rejudge request metadata.
REJUDGE_AUDIT_VERSION = 9

#: First archive version whose ``tasks.json`` rows carry ``auto_concluded``.
TASK_AUTO_CONCLUDED_VERSION = 9

#: First archive version whose custom-validator rows carry ``validator_type`` and
#: the output-checker comparison-rule columns, whose judgment entries carry
#: ``output_checker_attempts`` and whose test results carry ``internal_failure``
#: (#381, #8). Below it they may be absent: restore derives the strategy copy
#: from the problem row, restores no checker attempts and records no internal
#: failure.
OUTPUT_CHECKER_VERSION = 10

#: First archive version carrying the contest event log (#391): the
#: ``contest_events.json`` member and ``contest_event_id`` on judgment audit and
#: verdict override rows. Earlier archives may omit them. From this version
#: on, the event member and the link columns are required.
CONTEST_EVENTS_VERSION = 10

#: First archive version recording the snapshot generation of Web judgments.
JUDGMENT_PROVENANCE_VERSION = 10

#: First archive version for typed balloon retrievals and their delivery links.
BALLOON_RECONCILIATION_VERSION = 10
JUDGING_FIXES_MEMBER = "judging_fixes.json"
PENDING_REJUDGES_MEMBER = "pending_rejudges.json"

#: First archive version whose ``problem_language_limits.time_limit_ms`` is the
#: limit for one repetition rather than the budget shared by all of them.
PER_RUN_TIME_LIMIT_VERSION = 8

#: Names of the JSON members that must be present in a valid backup archive.
MANIFEST_MEMBER = "manifest.json"
PROBLEMS_MEMBER = "problems.json"
USERS_MEMBER = "users.json"
MEDIA_MEMBER = "media.json"
SUBMISSIONS_MEMBER = "submissions.json"
JUDGMENTS_MEMBER = "judgments.json"
CLARIFICATIONS_MEMBER = "clarifications.json"
TASKS_MEMBER = "tasks.json"
#: Optional below ``CONTEST_EVENTS_VERSION``, required from it (checked by event validation).
CONTEST_EVENTS_MEMBER = "contest_events.json"

REQUIRED_MEMBERS: tuple[str, ...] = (
    MANIFEST_MEMBER,
    PROBLEMS_MEMBER,
    USERS_MEMBER,
    SUBMISSIONS_MEMBER,
    JUDGMENTS_MEMBER,
    CLARIFICATIONS_MEMBER,
    TASKS_MEMBER,
)

#: Per-member uncompressed size cap (ZIP-bomb guard), in bytes.
MAX_MEMBER_BYTES = 256 * 1024 * 1024
#: Total uncompressed size cap across all members, in bytes.
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
#: Maximum compressed upload size accepted by the HTTP route.
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
#: Maximum uncompressed size of one JSON metadata member.
MAX_JSON_MEMBER_BYTES = 64 * 1024 * 1024
#: Maximum combined uncompressed size of JSON metadata members.
MAX_JSON_TOTAL_BYTES = 256 * 1024 * 1024
#: Maximum number of files in one backup archive.
MAX_ARCHIVE_MEMBERS = 100_000


@dataclass(frozen=True, slots=True)
class BackupIncludes:
    """Optional, sensitivity-gated payloads chosen at export time."""

    include_password_hashes: bool
    include_media: bool


@dataclass(frozen=True, slots=True)
class ContestBackupResult:
    """Outcome of building a contest backup archive."""

    filename: str
    include_password_hashes: bool
    include_media: bool


@dataclass(slots=True)
class ContestImportResult:
    """Outcome of a successful contest restore."""

    contest_id: str
    login_slug: str
    contest_name: str
    problem_count: int
    user_count: int
    submission_count: int
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class RestoreState:
    """Old-to-new identifier maps and created filesystem namespaces."""

    user_map: dict[str, str] = field(default_factory=dict)
    site_map: dict[str, str] = field(default_factory=dict)
    problem_map: dict[str, str] = field(default_factory=dict)
    test_case_ordinals: dict[str, int] = field(default_factory=dict)
    test_case_map: dict[str, str] = field(default_factory=dict)
    submission_map: dict[str, str] = field(default_factory=dict)
    judgment_map: dict[str, str] = field(default_factory=dict)
    clarification_map: dict[str, str] = field(default_factory=dict)
    task_map: dict[str, str] = field(default_factory=dict)
    event_map: dict[str, str] = field(default_factory=dict)
    created_problem_ids: list[str] = field(default_factory=list)


class ContestBackupError(ValueError):
    """Raised when a backup archive is malformed or cannot be restored."""


def remap_optional(mapping: Mapping[str, str], key: Any) -> str | None:
    """Remap an optional old identifier through a restore id map.

    Returns the new identifier for ``key`` when it is present, ``None`` when the
    old value was ``None`` (a genuinely absent reference).
    """
    return mapping.get(key) if key is not None else None
