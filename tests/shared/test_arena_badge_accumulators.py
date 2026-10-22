#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The streaming badge accumulators against their frozen list oracles (#322).

Each effort, window and Loco Coder rule became an accumulator fed one attempt at
a time, so a full pass never holds a user's history. Over random histories --
dense bursts, holidays, early mornings, long gaps, five timezones including the
America/St_Johns rollback, pending and failed attempts -- every list wrapper must
award exactly what the implementation frozen in ``tests/shared/badge_oracles``
awards, and the compact states must stay compact.
"""

from __future__ import annotations

import random
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from shared.enumerations import ArenaBadge, Verdict
from shared.services import arena_badge_rules_effort_low as low
from shared.services import arena_badge_rules_effort_medium as medium
from shared.services import arena_badge_rules_lists as lists
from shared.services.arena_badge_attempts import Attempt
from shared.services.arena_badge_data import NonAcEvent
from shared.services.arena_badge_rules_sequences import lococoder_awards
from tests.shared.badge_oracles import effort_low as low_oracle
from tests.shared.badge_oracles import effort_medium as medium_oracle
from tests.shared.badge_oracles import lists as lists_oracle
from tests.shared.badge_oracles import sequences as sequences_oracle

_ZONES = ("UTC", "America/Sao_Paulo", "Asia/Tokyo", "America/St_Johns", "Pacific/Kiritimati")
_VERDICTS = (Verdict.AC.value,) * 4 + (Verdict.WA.value,) * 3 + (Verdict.CE.value, Verdict.TLE.value, None)
_STARTS = (
    datetime(2025, 12, 24, 20, 0, tzinfo=UTC),
    datetime(2025, 12, 31, 22, 0, tzinfo=UTC),
    datetime(2009, 11, 1, 2, 0, tzinfo=UTC),  # America/St_Johns falls back at 02:31 UTC
    datetime(2026, 3, 6, 7, 0, tzinfo=UTC),
)
_LIST_RULES = (
    ("local_time_awards", low.local_time_awards, low_oracle.local_time_awards),
    ("syntax_slayer_awards", low.syntax_slayer_awards, low_oracle.syntax_slayer_awards),
    ("never_surrender_awards", low.never_surrender_awards, low_oracle.never_surrender_awards),
    ("polyglot_awards", low.polyglot_awards, low_oracle.polyglot_awards),
    ("marathon_awards", low.marathon_awards, low_oracle.marathon_awards),
    ("problem_count_awards", low.problem_count_awards, low_oracle.problem_count_awards),
    ("hat_trick_awards", medium.hat_trick_awards, medium_oracle.hat_trick_awards),
    ("comeback_awards", medium.comeback_awards, medium_oracle.comeback_awards),
)


def _history(rng: random.Random) -> list[Attempt]:
    """Return one user's random history in canonical ``(created_at, id)`` order."""
    zone = rng.choice(_ZONES)
    problems = [str(uuid.uuid4()) for _ in range(rng.randint(1, 14))]
    sets = [None, None, *(str(uuid.uuid4()) for _ in range(2))]
    at = rng.choice(_STARTS)
    attempts = []
    for _ in range(rng.randint(0, 60)):
        at += rng.choice(
            (timedelta(0), timedelta(seconds=40), timedelta(minutes=7), timedelta(hours=3), timedelta(hours=26))
            + ((timedelta(hours=800),) if rng.random() < 0.05 else ())
        )
        attempts.append(
            Attempt(
                user_id="user",
                problem_id=rng.choice(problems),
                submission_id=str(uuid.uuid4()),
                created_at=at,
                language_id=rng.choice(("c", "cpp", "py", "java", "go", "rust")),
                problem_set_id=rng.choice(sets),
                verdict=rng.choice(_VERDICTS),
                timezone=zone,
            )
        )
    return sorted(attempts, key=lambda attempt: attempt.key)


@pytest.mark.parametrize("seed", range(600))
def test_every_effort_rule_matches_its_oracle(seed: int) -> None:
    attempts = _history(random.Random(seed))
    for name, new, old in _LIST_RULES:
        assert new(attempts) == old(attempts), name  # type: ignore[arg-type]


def _sets_for(attempts: list[Attempt], rng: random.Random) -> tuple[dict[str, object], dict[str, object], set[str]]:
    """Return random set windows, as production and oracle ``_SetInfo``, and the user's classes."""
    new: dict[str, object] = {}
    old: dict[str, object] = {}
    for set_id in {a.problem_set_id for a in attempts if a.problem_set_id}:
        start = rng.choice((None, attempts[0].created_at, attempts[0].created_at + timedelta(hours=5)))
        end = rng.choice((None, attempts[-1].created_at, attempts[0].created_at + timedelta(hours=30)))
        problems = frozenset(rng.sample(sorted({a.problem_id for a in attempts}), k=1))
        class_id = rng.choice(("mine", "other"))
        new[set_id] = lists._SetInfo(class_id, start, end, problems)
        old[set_id] = lists_oracle._SetInfo(class_id, start, end, problems)
    return new, old, {"mine"}


@pytest.mark.parametrize("seed", range(300))
def test_the_window_rule_matches_its_oracle(seed: int) -> None:
    rng = random.Random(seed)
    attempts = _history(rng)
    new_sets, old_sets, classes = _sets_for(attempts, rng)
    assert lists._window_awards(attempts, new_sets, classes) == lists_oracle._window_awards(  # type: ignore[arg-type]
        attempts,  # type: ignore[arg-type]
        old_sets,  # type: ignore[arg-type]
        classes,
    )


@pytest.mark.parametrize("seed", range(300))
def test_loco_coder_matches_its_oracle(seed: int) -> None:
    rng = random.Random(seed)
    events = []
    for user in ("ana", "bea"):
        at = datetime(2026, 5, 4, 12, tzinfo=UTC)
        for _ in range(rng.randint(0, 25)):
            at += timedelta(seconds=rng.choice((0, 10, 30, 45, 91, 400)))
            event = NonAcEvent(user, rng.choice(("p1", "p2", "p3")), str(uuid.uuid4()), at, at)
            events.extend([event] * rng.choice((1, 1, 2)))  # tied DONE judgments repeat an event
    rng.shuffle(events)
    assert lococoder_awards(events) == sequences_oracle.lococoder_awards(events)


def test_a_dense_hat_trick_history_keeps_one_problem() -> None:
    rule = medium.HatTrickRule()
    at = datetime(2026, 5, 4, 12, tzinfo=UTC)
    for minute in range(5000):  # thousands of ACs on one problem inside 24 hours
        rule.feed(Attempt("u", "p", f"s{minute:05}", at + timedelta(seconds=17 * minute), "c", None, "AC", "UTC"))
    assert rule.state_size == 1
    assert rule.awards() == {}


def test_marathon_returns_to_a_day_left_behind() -> None:
    # America/St_Johns: from 02:30 to 02:30:59 UTC on 2009-11-01 it is November 1
    # locally, from 02:31 UTC October 31 again, and from 03:30 UTC November 1 for
    # good. Four problems on the first November 1, two on October 31, then the
    # fifth November 1 problem: only a rule that kept every day sees five.
    times = [
        (datetime(2009, 11, 1, 2, 30, 0, tzinfo=UTC), "p1"),
        (datetime(2009, 11, 1, 2, 30, 10, tzinfo=UTC), "p2"),
        (datetime(2009, 11, 1, 2, 30, 20, tzinfo=UTC), "p3"),
        (datetime(2009, 11, 1, 2, 30, 30, tzinfo=UTC), "p4"),
        (datetime(2009, 11, 1, 2, 31, tzinfo=UTC), "p6"),
        (datetime(2009, 11, 1, 2, 40, tzinfo=UTC), "p7"),
        (datetime(2009, 11, 1, 3, 31, tzinfo=UTC), "p5"),
    ]
    attempts = [
        Attempt("u", problem, f"s{index}", at, "c", None, Verdict.AC.value, "America/St_Johns")
        for index, (at, problem) in enumerate(times)
    ]
    assert low.marathon_awards(attempts) == low_oracle.marathon_awards(attempts) == {ArenaBadge.MARATHON: "s6"}  # type: ignore[arg-type]
