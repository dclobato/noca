#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Desired-state writer for the Arena badge ledger.

Every badge rule produces a :data:`BadgeAwards` mapping -- ``(user, badge)`` to
the submission that earned it -- rather than writing rows itself. This module
owns the only writes to ``arena_user_badges`` and turns that mapping into the
minimum set of statements that makes the table match it.

Two modes, and the difference is the whole reason the split exists:

* A **full** pass evaluated all history, so its mapping is the complete desired
  state: rows missing from the table are inserted, rows whose anchor moved are
  re-anchored, and rows the mapping does not name are revoked.
* An **incremental** pass saw only the submissions past its watermark, so its
  mapping is a subset of the truth. It may only insert. Revoking or re-anchoring
  from a partial view would delete every badge the pass did not happen to look
  at.

Writes are conditional by construction. The current rows are loaded once and
compared in memory, so a pass over an unchanged database issues no INSERT, no
UPDATE and no DELETE; the re-anchor statement additionally carries an
``IS DISTINCT FROM`` guard so it can never rewrite a row to the value it holds.
That matters because this table is now rewritten by every full reconciliation
rather than appended to, and an unconditional rewrite per holder per pass would
produce a dead tuple for every badge on the platform every cycle.

Each user's inserted awards are grouped into one durable notification per pass,
inserted in batches in the same transaction. Only rows returned by INSERT notify;
conflicts, surviving awards, re-anchors and revocations are silent. A re-earned
badge has a new row id and notifies again.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any
from typing import cast as typing_cast

from sqlalchemy import CursorResult, String, cast, column, delete, select, update, values
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema._base import _new_uuid, _utcnow
from shared.db_schema.arena import arena_user_badges
from shared.enumerations import ARENA_BADGE_METADATA, ArenaBadge, ArenaNotificationKind
from shared.services.arena_notification_service import ArenaNotificationDraft, create_arena_notifications

# The desired badge ledger: every (user, badge) a rule family says is currently
# earned, mapped to the submission that earned it. There is no NULL case -- a
# badge whose anchor cannot be derived is not awarded.
BadgeAwards = dict[tuple[str, ArenaBadge], str]

# Bound on the size of a single ``IN`` list, so a large revocation batch does not
# build one statement with tens of thousands of bind parameters.
_CHUNK = 1000

__all__ = ["BadgeAwards", "BadgeWriteCounts", "add_counts", "apply_badge_awards"]


@dataclass(frozen=True)
class BadgeWriteCounts:
    """What one application of a desired state changed.

    Attributes:
        inserted: Badge rows newly written.
        reanchored: Surviving rows whose awarding submission changed.
        revoked: Rows deleted because nothing earns them any more.
        notified: Users sent a ``BADGE_AWARDED`` notification, one per user with
            an inserted row.
    """

    inserted: int = 0
    reanchored: int = 0
    revoked: int = 0
    notified: int = 0


def add_counts(left: BadgeWriteCounts, right: BadgeWriteCounts) -> BadgeWriteCounts:
    """Return the field-wise sum of two write counts."""
    return BadgeWriteCounts(
        inserted=left.inserted + right.inserted,
        reanchored=left.reanchored + right.reanchored,
        revoked=left.revoked + right.revoked,
        notified=left.notified + right.notified,
    )


def _dialect_name(session: AsyncSession) -> str:
    """Return the SQL dialect name backing the session."""
    return str(session.get_bind().dialect.name)


def _chunks(values: list[str]) -> list[list[str]]:
    """Split ``values`` into ``_CHUNK``-sized lists."""
    return [values[start : start + _CHUNK] for start in range(0, len(values), _CHUNK)]


async def load_current_badges(session: AsyncSession, user_ids: Collection[str] | None) -> BadgeAwards:
    """Return the ledger as it stands, for ``user_ids`` or for everyone.

    Args:
        session: Active async session.
        user_ids: Restrict the load to these users, or ``None`` for the whole
            table (what a full pass needs in order to revoke).

    Returns:
        Each stored ``(user, badge)`` mapped to its anchoring submission.
    """
    statement = select(
        arena_user_badges.c.user_id,
        arena_user_badges.c.badge,
        arena_user_badges.c.submission_id,
    )
    if user_ids is None:
        rows = (await session.execute(statement)).all()
    else:
        rows = []
        for chunk in _chunks(sorted(user_ids)):
            rows.extend((await session.execute(statement.where(arena_user_badges.c.user_id.in_(chunk)))).all())
    return {(row.user_id, ArenaBadge(row.badge)): row.submission_id for row in rows}


async def apply_badge_awards(
    session: AsyncSession,
    desired: BadgeAwards,
    *,
    full_reconcile: bool,
    scope_user_ids: Collection[str] | None = None,
) -> BadgeWriteCounts:
    """Make ``arena_user_badges`` match ``desired``. Caller commits.

    A full pass may be applied in pieces. ``scope_user_ids`` names the users whose
    complete desired state ``desired`` is: the ledger is loaded for them only, and
    re-anchoring and revocation never reach anyone else. A scoped user absent from
    ``desired`` therefore loses every badge, which is how a holder without
    eligible history is revoked. Without a scope, a full pass covers the whole
    ledger.

    Args:
        session: Active async session (transaction owned by the caller).
        desired: The badges the rules say are currently earned. On a full pass
            this is the complete desired state of the scope; on an incremental
            pass it is a subset and only drives inserts.
        full_reconcile: Whether ``desired`` was derived from all history.
        scope_user_ids: The users a full pass covers in this call, or ``None``
            for every user. Ignored by an incremental pass. Every key of
            ``desired`` must belong to the scope.

    Returns:
        Counts of the rows inserted, re-anchored and revoked, and of the users notified.

    Raises:
        ValueError: When ``desired`` names a user outside ``scope_user_ids``.
    """
    if not full_reconcile:
        current = await load_current_badges(session, {user_id for user_id, _ in desired})
        inserted, notified = await _insert_missing(session, desired, current)
        return BadgeWriteCounts(inserted=inserted, notified=notified)
    if scope_user_ids is not None:
        scope = set(scope_user_ids)
        outside = {user_id for user_id, _ in desired} - scope
        if outside:
            raise ValueError(f"desired names {len(outside)} user(s) outside the scope")
    current = await load_current_badges(session, scope_user_ids)
    inserted, notified = await _insert_missing(session, desired, current)
    reanchored = await _reanchor(session, desired, current)
    revoked = await _revoke(session, desired, current)
    return BadgeWriteCounts(inserted=inserted, reanchored=reanchored, revoked=revoked, notified=notified)


async def _insert_missing(session: AsyncSession, desired: BadgeAwards, current: BadgeAwards) -> tuple[int, int]:
    """Insert every desired badge the ledger does not hold yet; return the rows and users notified."""
    rows = [
        {
            "id": _new_uuid(),
            "user_id": user_id,
            "badge": badge.value,
            "awarded_at": _utcnow(),
            "submission_id": submission_id,
        }
        for (user_id, badge), submission_id in sorted(desired.items(), key=lambda item: (item[0][0], item[0][1].value))
        if (user_id, badge) not in current
    ]
    if not rows:
        return 0, 0
    insert = sqlite_insert if _dialect_name(session) == "sqlite" else pg_insert
    inserted: list[Row[Any]] = []
    for start in range(0, len(rows), _CHUNK):
        inserted.extend(
            (
                await session.execute(
                    insert(arena_user_badges)
                    .values(rows[start : start + _CHUNK])
                    .on_conflict_do_nothing(index_elements=["user_id", "badge"])
                    .returning(arena_user_badges.c.id, arena_user_badges.c.user_id, arena_user_badges.c.badge)
                )
            ).all()
        )
    by_user: dict[str, list[tuple[str, ArenaBadge]]] = defaultdict(list)
    for award in inserted:
        by_user[award.user_id].append((award.id, award.badge))
    await _notify_awards(session, by_user)
    return len(inserted), len(by_user)


async def _notify_awards(session: AsyncSession, by_user: dict[str, list[tuple[str, ArenaBadge]]]) -> None:
    """Notify each user once for all badges actually inserted in this pass."""
    drafts = []
    for user_id, awards in sorted(by_user.items()):
        badges = sorted((badge.value for _, badge in awards))
        if len(badges) == 1:
            metadata = ARENA_BADGE_METADATA[badges[0]]
            title = "Badge earned"
            requirement = metadata["description"].rstrip(".")
            message = f"You earned the {metadata['label']} badge. Requirement: {requirement}."
        else:
            title = "Badges earned"
            names = ", ".join(ARENA_BADGE_METADATA[badge]["label"] for badge in badges)
            message = f"You earned {len(badges)} badges: {names}."
        drafts.append(
            ArenaNotificationDraft(
                user_id=user_id,
                notification_kind=ArenaNotificationKind.BADGE_AWARDED,
                title=title,
                message=message,
                source_ref=min(award_id for award_id, _ in awards),
                context={"badges": badges},
            )
        )
    await create_arena_notifications(session, drafts)


async def _reanchor(session: AsyncSession, desired: BadgeAwards, current: BadgeAwards) -> int:
    """Point surviving rows at their current canonical submission.

    A holder can keep a badge while the submission that best witnesses it moves:
    the anchored AC is rejudged off Accepted but another qualifying one remains,
    or a faster solution displaces the one that put a CLEAN_CODE holder in the
    band. Leaving the old anchor in place would satisfy ``NOT NULL`` while still
    naming work that no longer earns the badge.

    The moves go out in chunks, one ``UPDATE`` per chunk driven by a named
    ``VALUES`` CTE (SQLite rejects an aliased inline ``VALUES`` in ``FROM``). The
    ``IS DISTINCT FROM`` guard keeps a row that already holds its anchor from
    being rewritten. The count is the moves derived in memory, as before.
    """
    moves = sorted(
        (user_id, badge.value, submission_id)
        for (user_id, badge), submission_id in desired.items()
        if current.get((user_id, badge), submission_id) != submission_id
    )
    table = arena_user_badges
    for start in range(0, len(moves), _CHUNK):
        moved = (
            values(
                column("user_id", String),
                column("badge", String),
                column("submission_id", String),
                name="moved",
            )
            .data(moves[start : start + _CHUNK])
            .cte("moved")
        )
        await session.execute(
            update(table)
            .where(
                table.c.user_id == moved.c.user_id,
                table.c.badge == cast(moved.c.badge, table.c.badge.type),
                table.c.submission_id.is_distinct_from(moved.c.submission_id),
            )
            .values(submission_id=moved.c.submission_id)
        )
    return len(moves)


async def _revoke(session: AsyncSession, desired: BadgeAwards, current: BadgeAwards) -> int:
    """Delete every held badge the full pass no longer derives."""
    stale: dict[ArenaBadge, list[str]] = defaultdict(list)
    for user_id, badge in current:
        if (user_id, badge) not in desired:
            stale[badge].append(user_id)
    revoked = 0
    for badge, user_ids in stale.items():
        for chunk in _chunks(sorted(user_ids)):
            result = typing_cast(
                CursorResult[Any],
                await session.execute(
                    delete(arena_user_badges).where(
                        arena_user_badges.c.badge == badge.value,
                        arena_user_badges.c.user_id.in_(chunk),
                    )
                ),
            )
            revoked += int(result.rowcount or 0)
    return revoked
