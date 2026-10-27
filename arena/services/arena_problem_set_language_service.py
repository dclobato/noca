#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Language policy of Arena problem sets.

A set either accepts every globally active language (``ALL``, the default, which
follows languages activated later) or only a selection (``SELECTED``) stored in
``arena_problem_set_languages``. The policy never enables a globally inactive
language: the submission service still refuses those on its own.

This module is the single rule used by the management page, the submission form
and the submission service, so the three can never disagree. Like the other
problem-set services it takes an explicit ``AsyncSession`` and never commits.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problem_sets import ArenaProblemSet
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetValidationError,
    _as_utc,
    _assert_teacher,
    _load_set_and_class,
    _lock_current_set,
)
from shared.db_schema import languages as _languages
from shared.db_schema.arena import arena_problem_set_languages as _set_languages
from shared.db_schema.arena import arena_problem_sets as _problem_sets
from shared.enumerations import ArenaProblemSetLanguageMode, ArenaRole
from shared.language_registry import ace_mode_for_language_id, default_stub_for_language_id


@dataclass(frozen=True)
class LanguagePolicy:
    """The stored language policy of one problem set.

    Attributes:
        mode: ``ALL`` or ``SELECTED``.
        selected_ids: Languages of a ``SELECTED`` set; empty for ``ALL``.
    """

    mode: ArenaProblemSetLanguageMode
    selected_ids: frozenset[str]

    def allows(self, language_id: str) -> bool:
        """Return whether the policy admits the language (global activity is checked elsewhere).

        Args:
            language_id: Language key of the submission.

        Returns:
            bool: True for every language under ``ALL``, otherwise membership in the selection.
        """
        return self.mode is ArenaProblemSetLanguageMode.ALL or language_id in self.selected_ids


@dataclass(frozen=True)
class LanguageOption:
    """One active language offered by the submission form.

    Attributes:
        id: Language key.
        name: Display name.
        ace_mode: Ace editor mode for syntax highlighting.
        stub: Default starter code.
        set_allowed: Whether the candidate problem set accepts it (True without a set).
        source_filename: The file the judge compiles (``main.cpp``), whose extension
            lets an uploaded source pick its language.
    """

    id: str
    name: str
    ace_mode: str
    stub: str
    set_allowed: bool
    source_filename: str = ""


@dataclass(frozen=True)
class SubmissionLanguageChoices:
    """Active languages for the submission form and the candidate set's policy summary.

    Attributes:
        options: Every globally active language, ordered by name.
        accepts_all: True when there is no candidate set or it accepts every language.
        allowed_names: Names of the active languages the set accepts (``SELECTED`` only).
    """

    options: list[LanguageOption]
    accepts_all: bool
    allowed_names: list[str]

    @property
    def none_available(self) -> bool:
        """Return True when the set accepts no language that is currently active."""
        return not self.accepts_all and not self.allowed_names


@dataclass(frozen=True)
class ManageLanguageRow:
    """One language as the management page shows it.

    Attributes:
        id: Language key.
        name: Display name.
        active: Whether the language is globally active.
        selected: Whether the set's stored selection contains it.
    """

    id: str
    name: str
    active: bool
    selected: bool


@dataclass(frozen=True)
class ManageLanguageContext:
    """The policy form of the management page.

    Attributes:
        mode: The set's current mode.
        rows: Active languages plus inactive ones that are still selected.
    """

    mode: ArenaProblemSetLanguageMode
    rows: list[ManageLanguageRow]


def is_problem_set_closed(problem_set: ArenaProblemSet, now: datetime) -> bool:
    """Return whether the set is closed: frozen, or past a deadline (no deadline means open).

    Args:
        problem_set: The problem set.
        now: Current instant.

    Returns:
        bool: True when the set no longer accepts changes to its language policy.
    """
    if problem_set.membership_frozen_at is not None:
        return True
    return problem_set.deadline is not None and _as_utc(problem_set.deadline) <= _as_utc(now)


async def load_language_policy(session: AsyncSession, set_id: str) -> LanguagePolicy:
    """Read a set's language policy.

    Args:
        session: Active database session.
        set_id: Problem set UUID.

    Returns:
        LanguagePolicy: The stored mode and selection.

    Raises:
        ArenaProblemSetNotFoundError: When the set does not exist (never read as ``ALL``).
    """
    mode = await session.scalar(select(_problem_sets.c.language_mode).where(_problem_sets.c.id == set_id))
    if mode is None:
        raise ArenaProblemSetNotFoundError("Problem set does not exist.")
    mode = ArenaProblemSetLanguageMode(mode)
    if mode is ArenaProblemSetLanguageMode.ALL:
        return LanguagePolicy(mode=mode, selected_ids=frozenset())
    rows = await session.scalars(select(_set_languages.c.language_id).where(_set_languages.c.problem_set_id == set_id))
    return LanguagePolicy(mode=mode, selected_ids=frozenset(rows))


async def submission_language_choices(
    session: AsyncSession, *, problem_set_id: str | None
) -> SubmissionLanguageChoices:
    """Build the submission form's language options for the set the form ties to.

    Args:
        session: Active database session.
        problem_set_id: The candidate set of the form, or None for free practice only.

    Returns:
        SubmissionLanguageChoices: Every active language flagged by the set's policy.
    """
    policy = await load_language_policy(session, problem_set_id) if problem_set_id is not None else None
    rows = (
        await session.execute(
            select(_languages.c.id, _languages.c.name, _languages.c.source_filename)
            .where(_languages.c.active.is_(True))
            .order_by(_languages.c.name)
        )
    ).all()
    options = [
        LanguageOption(
            id=row.id,
            name=row.name,
            ace_mode=ace_mode_for_language_id(row.id),
            stub=default_stub_for_language_id(row.id),
            set_allowed=policy is None or policy.allows(row.id),
            source_filename=row.source_filename or "",
        )
        for row in rows
    ]
    accepts_all = policy is None or policy.mode is ArenaProblemSetLanguageMode.ALL
    allowed_names = [] if accepts_all else [option.name for option in options if option.set_allowed]
    return SubmissionLanguageChoices(options=options, accepts_all=accepts_all, allowed_names=allowed_names)


async def manage_language_context(session: AsyncSession, set_id: str) -> ManageLanguageContext:
    """Build the management page's policy form.

    Args:
        session: Active database session.
        set_id: Problem set UUID.

    Returns:
        ManageLanguageContext: The mode plus active languages and still-selected inactive ones.
    """
    policy = await load_language_policy(session, set_id)
    rows = (
        await session.execute(
            select(_languages.c.id, _languages.c.name, _languages.c.active)
            .where(_languages.c.active.is_(True) | _languages.c.id.in_(policy.selected_ids))
            .order_by(_languages.c.name)
        )
    ).all()
    return ManageLanguageContext(
        mode=policy.mode,
        rows=[
            ManageLanguageRow(id=row.id, name=row.name, active=bool(row.active), selected=row.id in policy.selected_ids)
            for row in rows
        ],
    )


async def update_language_policy(
    session: AsyncSession,
    *,
    actor_id: str,
    actor_role: ArenaRole,
    class_id: str,
    set_id: str,
    mode: str,
    language_ids: Sequence[str],
    now: datetime,
) -> ArenaProblemSet:
    """Replace a set's language policy (assigned teacher or admin, open sets only).

    Takes the derived-data lock and then the set row lock, the order schedule
    edits, stop-now and reopen use. A tied submission decides under that same row
    lock, so it sees either the old policy or the new one, never a mix.

    Args:
        session: Active database session (caller commits).
        actor_id: Acting user UUID.
        actor_role: Acting user role.
        class_id: Class the request addressed; must own the set.
        set_id: Problem set UUID.
        mode: Requested mode, ``ALL`` or ``SELECTED``.
        language_ids: Selected language keys (ignored for ``ALL``).
        now: Current instant.

    Returns:
        ArenaProblemSet: The updated set.

    Raises:
        ArenaProblemSetNotFoundError: When the set does not exist or belongs to another class.
        ArenaProblemSetPermissionError: When the actor may not manage the set.
        ArenaProblemSetValidationError: When the set is closed or the request is invalid.
    """
    problem_set, arena_class = await _load_set_and_class(session, set_id)
    if problem_set.class_id != class_id:
        raise ArenaProblemSetNotFoundError("Problem set does not exist.")
    _assert_teacher(arena_class, actor_id=actor_id, actor_role=actor_role)
    problem_set = await _lock_current_set(session, set_id)
    if is_problem_set_closed(problem_set, now):
        raise ArenaProblemSetValidationError("Language settings of a closed problem set cannot be changed.")
    try:
        new_mode = ArenaProblemSetLanguageMode(mode)
    except ValueError as exc:
        raise ArenaProblemSetValidationError("Choose a valid language mode.") from exc
    selected = sorted({language_id.strip() for language_id in language_ids if language_id.strip()})
    if new_mode is ArenaProblemSetLanguageMode.SELECTED:
        await _validate_selection(session, selected)
    await session.execute(delete(_set_languages).where(_set_languages.c.problem_set_id == set_id))
    if new_mode is ArenaProblemSetLanguageMode.SELECTED:
        await session.execute(
            _set_languages.insert(),
            [{"problem_set_id": set_id, "language_id": language_id} for language_id in selected],
        )
    problem_set.language_mode = new_mode
    await session.flush()
    return problem_set


async def _validate_selection(session: AsyncSession, selected: list[str]) -> None:
    """Refuse an empty selection, unknown languages, or a selection with no active language."""
    if not selected:
        raise ArenaProblemSetValidationError("Select at least one language.")
    found = {
        row.id: bool(row.active)
        for row in await session.execute(
            select(_languages.c.id, _languages.c.active).where(_languages.c.id.in_(selected))
        )
    }
    if len(found) != len(selected):
        raise ArenaProblemSetValidationError("A selected language does not exist.")
    if not any(found.values()):
        raise ArenaProblemSetValidationError("Select at least one active language.")
