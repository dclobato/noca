#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The per-user badge families of a full pass, fed from one streamed read (#322).

:func:`page_badges` reads a page's history once (``arena_badge_history``) and
feeds every submission to the accumulators of its user: the per-AC badges,
streaks, the language tiers, This Is the Way, Loco Coder, the low- and
medium-effort rules, and PHOTO_FINISH / EARLY_BIRD. When the stream moves to the
next user, the finished user's accumulators yield their awards and are dropped,
so what a page holds is bounded by its users, never by their histories.

The gates are the Python pass's. Only users with an **event** -- an Accepted
judgment with a ``finished_at`` -- are evaluated by the per-AC, streak, effort,
language and This Is the Way families, and the language tiers count only the
problems the user has an event on. Loco Coder reads non-AC events, whoever has
them. The population badges come from ``arena_badge_population`` instead.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ArenaBadge, JudgmentStatus
from shared.services.arena_badge_attempts import Attempt
from shared.services.arena_badge_data import AcEvent, NonAcEvent
from shared.services.arena_badge_history import SubmissionRecord, stream_history
from shared.services.arena_badge_rules import StreakRule
from shared.services.arena_badge_rules_catalogue import LanguageRule
from shared.services.arena_badge_rules_effort_low import (
    AttemptRule,
    LocalTimeRule,
    MarathonRule,
    NeverSurrenderRule,
    PolyglotRule,
    ProblemCountRule,
    SyntaxSlayerRule,
)
from shared.services.arena_badge_rules_effort_medium import ComebackRule, HatTrickRule
from shared.services.arena_badge_rules_lists import WindowRule
from shared.services.arena_badge_rules_per_ac import PerAcAccumulator
from shared.services.arena_badge_rules_sequences import LocoCoderRule, ThisIsTheWayRule
from shared.services.arena_badge_writer import BadgeAwards
from shared.services.user_timezone import timezone_name_for_country

__all__ = ["PageBadges", "page_badges"]

_DONE = JudgmentStatus.DONE.value


@dataclass
class PageBadges:
    """What one page of users earns from their own histories.

    Attributes:
        awards: The page's per-user awards.
        streak_rows: The ``arena_user_ratings`` streak columns to upsert.
        last_finished_at: The newest event ``finished_at`` the page saw.
    """

    awards: BadgeAwards = field(default_factory=dict)
    streak_rows: list[dict[str, object]] = field(default_factory=list)
    last_finished_at: datetime | None = None


class _UserPass:
    """Every per-user accumulator of one user, fed their records in order."""

    def __init__(self, record: SubmissionRecord) -> None:
        self.user_id = record.user_id
        self._timezone = timezone_name_for_country(record.country_code, record.subdivision_code)
        self._has_event = False
        self._event_problems: set[str] = set()
        self.last_finished_at: datetime | None = None
        self._per_ac = PerAcAccumulator()
        self._streak = StreakRule(self._timezone)
        self._languages = LanguageRule()
        self._this_is_the_way = ThisIsTheWayRule()
        self._loco = LocoCoderRule()
        self._window = WindowRule()
        self._effort: tuple[AttemptRule, ...] = (
            LocalTimeRule(),
            SyntaxSlayerRule(),
            NeverSurrenderRule(),
            PolyglotRule(),
            MarathonRule(),
            ProblemCountRule(),
            HatTrickRule(),
            ComebackRule(),
        )

    def _saw(self, finished_at: datetime) -> None:
        if self.last_finished_at is None or finished_at > self.last_finished_at:
            self.last_finished_at = finished_at

    def feed(self, record: SubmissionRecord) -> None:
        """Feed one submission: its judgment rows first, then the submission itself."""
        for row in record.judgments:
            if row.is_accepted:
                self._streak.feed(record.created_at, record.submission_id)
                self._languages.feed(record.problem_id, record.language_id, record.submission_id)
                if row.finished_at is not None:
                    self._has_event = True
                    self._event_problems.add(record.problem_id)
                    self._saw(row.finished_at)
                    self._per_ac.event(self._event(record, row.finished_at, row.wall_ms, row.memory_kb))
            elif row.status == _DONE and row.verdict is not None and row.finished_at is not None:
                self._saw(row.finished_at)
                self._loco.feed(
                    NonAcEvent(
                        user_id=record.user_id,
                        problem_id=record.problem_id,
                        submission_id=record.submission_id,
                        created_at=record.created_at,
                        finished_at=row.finished_at,
                    )
                )
            if row.status == _DONE and row.verdict is not None:
                self._this_is_the_way.feed(record.problem_id, row.verdict, record.submission_id)
        active = record.active
        if active is not None:
            # An event precedes its own submission's history row: an AC is never
            # its own predecessor.
            self._per_ac.submission(record.user_id, record.problem_id, active.verdict)
        attempt = Attempt(
            user_id=record.user_id,
            problem_id=record.problem_id,
            submission_id=record.submission_id,
            created_at=record.created_at,
            language_id=record.language_id,
            problem_set_id=record.problem_set_id,
            verdict=active.verdict if active is not None and active.status == _DONE else None,
            timezone=self._timezone,
        )
        for rule in self._effort:
            rule.feed(attempt)
        self._window.feed(attempt, record.set_window)

    def _event(self, record: SubmissionRecord, finished_at: datetime, wall: int | None, memory: int | None) -> AcEvent:
        return AcEvent(
            user_id=record.user_id,
            problem_id=record.problem_id,
            problem_set_id=record.problem_set_id,
            submission_id=record.submission_id,
            created_at=record.created_at,
            finished_at=finished_at,
            wall_ms=wall,
            memory_kb=memory,
            country_code=record.country_code,
            subdivision_code=record.subdivision_code,
        )

    def finish(self, page: PageBadges) -> None:
        """Add the user's awards and streak columns to ``page``."""
        user_id = self.user_id
        if self.last_finished_at is not None and (
            page.last_finished_at is None or self.last_finished_at > page.last_finished_at
        ):
            page.last_finished_at = self.last_finished_at
        if self._loco.anchor:
            page.awards[(user_id, ArenaBadge.LOCO_CODER)] = self._loco.anchor
        if not self._has_event:
            return
        page.awards |= self._per_ac.awards
        row, strikes = self._streak.result(user_id)
        if row is not None:
            page.streak_rows.append(row)
        page.awards |= strikes
        for rule in self._effort:
            page.awards |= {(user_id, badge): anchor for badge, anchor in rule.awards().items()}
        page.awards |= {(user_id, badge): anchor for badge, anchor in self._window.awards().items()}
        page.awards |= self._languages.awards(user_id, self._event_problems)
        if self._this_is_the_way.anchor:
            page.awards[(user_id, ArenaBadge.THIS_IS_THE_WAY)] = self._this_is_the_way.anchor


async def page_badges(
    session: AsyncSession, user_ids: list[str], *, yield_per: int | None = None, staged_members: bool = False
) -> PageBadges:
    """Derive the per-user badges of one page from its streamed history.

    Args:
        session: Active async session; nothing else runs on it during the read.
        user_ids: The page's users.
        yield_per: Rows per fetch of the history cursor.
        staged_members: Whether ``badge_pass_members`` is staged, as on the full
            pass (see ``arena_badge_history.stream_history``).

    Returns:
        The page's awards, streak columns and newest event ``finished_at``.
    """
    page = PageBadges()
    current: _UserPass | None = None
    async for record in stream_history(session, user_ids, yield_per=yield_per, staged_members=staged_members):
        if current is None or record.user_id != current.user_id:
            if current is not None:
                current.finish(page)
            current = _UserPass(record)
        current.feed(record)
    if current is not None:
        current.finish(page)
    return page
