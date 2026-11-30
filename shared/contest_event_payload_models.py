#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Pydantic models of the contest event payload parts (#391).

Every part refuses unknown keys and is immutable. Public parts hold only typed values
(numbers, flags, bounded labels): they are the only data a public reader returns, so
no free-form field may carry arbitrary text. :mod:`shared.contest_event_payloads`
maps each kind to its public and staff part and normalizes payloads against them.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints

Scalar = str | int | bool | None


class _Part(BaseModel):
    """Base of every payload part: strict about unknown keys, immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Empty(_Part):
    """A part with no fields."""


class ValueChange(_Part):
    """One field's value before and after a change (staff parts only)."""

    old: Scalar
    new: Scalar


class NumberChange(_Part):
    """A numeric or boolean setting before and after a change; never free text."""

    old: StrictInt | StrictBool | None
    new: StrictInt | StrictBool | None


#: The stored fallback limit columns of a problem.
FallbackColumn = Literal["time_limit_ms", "memory_limit_kb", "pids_limit", "output_limit_in_bytes"]
#: A language id, as used for per-language overrides.
LanguageId = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class ProblemSnapshot(_Part):
    """A problem as it was named when the event happened."""

    letter: str = Field(max_length=8)
    title: str = Field(max_length=256)


class UserSnapshot(_Part):
    """The user an event is about, as named when it happened."""

    username: str = Field(max_length=128)
    fullname: str = Field(max_length=256)
    role: str = Field(max_length=16)
    site: str | None = Field(default=None, max_length=128)


class ChiefJudgeChange(_Part):
    """Chief-judge labels before and after a change (``None`` means no chief judge)."""

    old: str | None = Field(max_length=320)
    new: str | None = Field(max_length=320)


class LimitValues(_Part):
    """One stored set of limits (a problem fallback or a per-language override)."""

    time_limit_ms: int | None = None
    memory_limit_kb: int | None = None
    pids_limit: int | None = None
    output_limit_in_bytes: int | None = None
    repetitions: int | None = None


class OverrideChange(_Part):
    """A per-language override row added, changed or removed."""

    change: Literal["added", "changed", "removed"]
    old: LimitValues | None = None
    new: LimitValues | None = None


class TaskSnapshot(_Part):
    """A staff task as it was when the event happened (the row may be deleted)."""

    task_type: str = Field(max_length=32)
    balloon_type: Literal["BALLOON", "FIRST_BALLOON"] | None = None
    team: str | None = Field(default=None, max_length=320)
    problem: ProblemSnapshot | None = None


class BatchRef(_Part):
    """The source batch of a batch event. Not portable: cleared on restore."""

    batch_id: str | None = Field(default=None, max_length=36)


# --- per-kind parts --------------------------------------------------------------------------------


class RejudgePublic(_Part):
    """Public part of an individual rejudge: only that one submission was rejudged."""

    submission_count: Literal[1] = 1


class RejudgeStaff(_Part):
    """Staff part of an individual rejudge: the superseded judgment's state."""

    from_status: str | None = None
    from_verdict: str | None = None
    recovery: bool = False


class LimitBatchPublic(_Part):
    """Public part of a limit-change batch rejudge."""

    language: str = Field(max_length=128)
    queued_count: int = Field(ge=0)


class RecoveryBatchPublic(_Part):
    """Public part of a failure-recovery batch: the problems covered and the count."""

    problems: list[ProblemSnapshot]
    recovered_count: int = Field(ge=0)


class AnnouncementRef(_Part):
    """A recovery batch announcement for one affected problem."""

    problem_id: str = Field(min_length=1, max_length=36)
    clarification_id: str = Field(min_length=1, max_length=36)


class RecoveryBatchStaff(BatchRef):
    """Staff part of a failure-recovery batch."""

    #: Remapped on restore; kept so filters and link checks know the batch's problems.
    problem_ids: list[str] = Field(default_factory=list)
    skipped_count: int = Field(default=0, ge=0)
    additional_announcements: list[AnnouncementRef] = Field(default_factory=list)


class JudgingFixPublic(_Part):
    """Public part of a judging-data fix event (#389)."""

    submission_count: int | None = Field(default=None, ge=0)


class OverrideStaff(_Part):
    """Staff part of a verdict override."""

    original_verdict: str
    new_verdict: str


class OverrideSupersededStaff(OverrideStaff):
    """Staff part of an override superseded by a rejudge."""

    override_timestamp_seconds: int | None = None


class UserAddedStaff(_Part):
    """Staff part of a user added after the start."""

    subject: UserSnapshot
    chief_judge: ChiefJudgeChange | None = None


UserField = Literal["fullname", "role", "site", "location", "allow_concurrent_login"]


class UserUpdatedStaff(_Part):
    """Staff part of a user edited while the contest runs."""

    subject: UserSnapshot
    changes: dict[UserField, ValueChange] = Field(default_factory=dict)
    #: Only the fact of a change, never a value.
    credentials_changed: list[Literal["email", "password"]] = Field(default_factory=list)
    chief_judge: ChiefJudgeChange | None = None


class BalloonStaff(_Part):
    """Staff part of a balloon delivery or retrieval change."""

    task: TaskSnapshot


class BalloonAdjustmentStaff(BalloonStaff):
    """A new or reinstated delivery created by reconciliation."""

    action: Literal["created", "restored"]


PublicTimingField = Literal["duration_minutes", "stop_answers_after", "stop_updating_scoreboard"]
TimeoutField = Literal["clarifications_timeout_minutes", "tasks_timeout_minutes", "review_timeout_minutes"]
PublicSettingField = Literal[
    "duration_minutes",
    "stop_answers_after",
    "stop_updating_scoreboard",
    "allow_print_requests",
    "release_problem_set_after_end",
]


class TimingPublic(_Part):
    """Public timing fields of an early end."""

    changes: dict[PublicTimingField, NumberChange] = Field(default_factory=dict)


class TimingStaff(_Part):
    """Staff timing fields (timeouts) of an early end."""

    changes: dict[TimeoutField, NumberChange] = Field(default_factory=dict)


class StartedEarlyPublic(_Part):
    """Public part of an early start: the start time before and after."""

    old_start_time: str = Field(max_length=40)
    new_start_time: str = Field(max_length=40)


class SitesChange(_Part):
    """The contest's site names before and after a change."""

    old: list[str]
    new: list[str]


class SettingsPublic(_Part):
    """Public fields of a settings change."""

    changes: dict[PublicSettingField, NumberChange] = Field(default_factory=dict)


class SettingsStaff(_Part):
    """Staff-only fields of a settings change."""

    changes: dict[TimeoutField, NumberChange] = Field(default_factory=dict)
    sites: SitesChange | None = None


class LimitsPublic(_Part):
    """Public part of a limits change: what was stored and what it changed."""

    fallback: dict[FallbackColumn, NumberChange] = Field(default_factory=dict)
    overrides: dict[LanguageId, OverrideChange] = Field(default_factory=dict)
    #: Languages whose effective limits changed.
    effective_languages: list[LanguageId] = Field(default_factory=list)
    #: Whether any judged submission was affected (a rejudge batch was created).
    affected: bool = False
