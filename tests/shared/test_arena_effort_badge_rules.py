#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Pure-rule tests for the low- and medium-effort Arena badges (no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from shared.enumerations import ArenaBadge, Verdict
from shared.services.arena_badge_attempts import Attempt
from shared.services.arena_badge_rules_effort_low import (
    local_time_awards,
    marathon_awards,
    never_surrender_awards,
    polyglot_awards,
    problem_count_awards,
    syntax_slayer_awards,
)
from shared.services.arena_badge_rules_effort_medium import category_awards, comeback_awards, hat_trick_awards

T0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


def att(
    n: int,
    problem: str = "p1",
    verdict: str | None = Verdict.AC.value,
    at: datetime = T0,
    lang: str = "gcc",
    tz: str = "UTC",
) -> Attempt:
    """Build an attempt with a sortable id."""
    return Attempt("u", problem, f"s{n:04d}", at, lang, None, verdict, tz)


def test_early_riser_boundaries() -> None:
    """05:00 and 06:59:59 qualify; 07:00 and 04:59:59 do not."""
    day = datetime(2026, 3, 10, tzinfo=UTC)
    assert local_time_awards([att(1, at=day.replace(hour=5))]) == {ArenaBadge.EARLY_RISER: "s0001"}
    assert ArenaBadge.EARLY_RISER in local_time_awards([att(1, at=day.replace(hour=6, minute=59, second=59))])
    assert ArenaBadge.EARLY_RISER not in local_time_awards([att(1, at=day.replace(hour=7))])
    assert ArenaBadge.EARLY_RISER not in local_time_awards([att(1, at=day.replace(hour=4, minute=59, second=59))])


def test_early_riser_uses_local_zone_and_only_ac() -> None:
    """08:00 UTC is 05:00 in Sao Paulo (-03); a non-AC attempt never qualifies."""
    at = datetime(2026, 3, 10, 8, 0, tzinfo=UTC)
    assert ArenaBadge.EARLY_RISER in local_time_awards([att(1, at=at, tz="America/Sao_Paulo")])
    assert not local_time_awards([att(1, at=at, tz="America/Sao_Paulo", verdict=Verdict.WA.value)])


def test_holidays_use_local_date_in_any_year() -> None:
    """25/12 and 01/01 in the local zone, any year, anchor the first such AC."""
    xmas = [att(1, at=datetime(2024, 12, 25, 10, tzinfo=UTC)), att(2, at=datetime(2025, 12, 25, 10, tzinfo=UTC))]
    assert local_time_awards(xmas)[ArenaBadge.SANTAS_HELPER] == "s0001"
    new_year = att(3, at=datetime(2026, 1, 1, 2, 0, tzinfo=UTC), tz="America/Sao_Paulo")  # 31/12 local
    assert ArenaBadge.NEW_YEAR_CODER not in local_time_awards([new_year])
    assert ArenaBadge.NEW_YEAR_CODER in local_time_awards([att(4, at=datetime(2026, 1, 1, 12, tzinfo=UTC))])


def test_syntax_slayer_requires_adjacent_ce_on_same_problem() -> None:
    """CE->AC awards; CE->WA->AC and CE->unjudged->AC do not; other problems do not interfere."""
    ce, wa, ac = Verdict.CE.value, Verdict.WA.value, Verdict.AC.value
    assert syntax_slayer_awards([att(1, verdict=ce), att(2, verdict=ac)]) == {ArenaBadge.SYNTAX_SLAYER: "s0002"}
    assert not syntax_slayer_awards([att(1, verdict=ce), att(2, verdict=wa), att(3, verdict=ac)])
    assert not syntax_slayer_awards([att(1, verdict=ce), att(2, verdict=None), att(3, verdict=ac)])
    assert syntax_slayer_awards([att(1, verdict=ce), att(2, "p2", wa), att(3, verdict=ac)])
    assert not syntax_slayer_awards([att(1, verdict=ce)])


def test_never_surrender_needs_ten_wrong_answers_not_consecutive() -> None:
    """9 WAs do not suffice, 10 do, and interleaved attempts still count."""
    wa = Verdict.WA.value
    nine = [att(i, verdict=wa) for i in range(9)] + [att(99)]
    assert not never_surrender_awards(nine)
    mixed = [att(i, verdict=wa) for i in range(5)] + [att(50, "p2")] + [att(i, verdict=wa) for i in range(5, 10)]
    assert never_surrender_awards(mixed + [att(99)]) == {ArenaBadge.NEVER_SURRENDER: "s0099"}


def test_polyglot_counts_distinct_language_ids_even_on_one_problem() -> None:
    """4 ids do not suffice; the 5th AC anchors, same problem included."""
    four = [att(i, lang=f"l{i}") for i in range(4)]
    assert not polyglot_awards(four)
    assert polyglot_awards(four + [att(5, lang="l5")]) == {ArenaBadge.POLYGLOT: "s0005"}
    assert not polyglot_awards([att(i, lang=f"l{i}", verdict=Verdict.WA.value) for i in range(6)])


def test_marathon_counts_distinct_problems_per_local_day() -> None:
    """5 distinct problems in a day; 5 ACs of one problem do not."""
    same = [att(i, "p1", at=T0 + timedelta(minutes=i)) for i in range(5)]
    assert not marathon_awards(same)
    five = [att(i, f"p{i}", at=T0 + timedelta(minutes=i)) for i in range(5)]
    assert marathon_awards(five) == {ArenaBadge.MARATHON: "s0004"}
    spread = [att(i, f"p{i}", at=T0 + timedelta(days=i)) for i in range(5)]
    assert not marathon_awards(spread)


def test_problem_counts_anchor_on_nth_first_ac_by_submission_order() -> None:
    """Levels anchor to the AC reaching the Nth problem; repeat ACs do not add problems."""
    attempts = [att(i, f"p{i % 50}", at=T0 + timedelta(minutes=i)) for i in range(60)]
    awards = problem_count_awards(attempts)
    assert awards[ArenaBadge.PROBLEMS_10] == "s0009"
    assert awards[ArenaBadge.PROBLEMS_25] == "s0024"
    assert awards[ArenaBadge.PROBLEMS_50] == "s0049"
    assert ArenaBadge.PROBLEMS_100 not in awards
    assert ArenaBadge.PROBLEMS_50 not in problem_count_awards(attempts[:49])


def test_hat_trick_window_is_inclusive_at_24_hours() -> None:
    """3 problems in exactly 24h count; 24h and 1s do not."""
    ok = [att(1, "a", at=T0), att(2, "b", at=T0 + timedelta(hours=12)), att(3, "c", at=T0 + timedelta(hours=24))]
    assert hat_trick_awards(ok) == {ArenaBadge.HAT_TRICK: "s0003"}
    late = [*ok[:2], att(3, "c", at=T0 + timedelta(hours=24, seconds=1))]
    assert not hat_trick_awards(late)
    assert not hat_trick_awards([att(i, "a", at=T0 + timedelta(minutes=i)) for i in range(3)])


def test_comeback_gap_is_720_hours_over_any_previous_submission() -> None:
    """The first submission never qualifies; 719h59m59s fails; 720h passes; any result resets."""
    gap = timedelta(hours=720)
    assert not comeback_awards([att(1)])
    assert comeback_awards([att(1, verdict=None), att(2, at=T0 + gap)]) == {ArenaBadge.COMEBACK: "s0002"}
    assert not comeback_awards([att(1), att(2, at=T0 + gap - timedelta(seconds=1))])
    middle = [att(1), att(2, verdict=Verdict.WA.value, at=T0 + timedelta(hours=400)), att(3, at=T0 + gap)]
    assert not comeback_awards(middle)


def test_explorer_and_full_house_use_current_taxonomy() -> None:
    """4 categories are not enough; a multicategory problem can complete 5; empty universe never awards."""
    cats = {"p1": {"a"}, "p2": {"b"}, "p3": {"c"}, "p4": {"d"}, "p5": {"e", "a"}}
    solved = [att(i, f"p{i}") for i in range(1, 5)]
    assert not category_awards(solved, cats, {"a", "b", "c", "d", "e"})
    done = category_awards([*solved, att(5, "p5")], cats, {"a", "b", "c", "d", "e"})
    assert done == {ArenaBadge.EXPLORER: "s0005", ArenaBadge.FULL_HOUSE: "s0005"}
    assert not category_awards([*solved, att(5, "p5")], cats, set()).get(ArenaBadge.FULL_HOUSE)
    three = category_awards([att(1, "p1"), att(2, "p2"), att(3, "p3")], cats, {"a", "b", "c"})
    assert three == {ArenaBadge.FULL_HOUSE: "s0003"}


def test_problem_count_levels_hold_at_n_minus_one_and_n() -> None:
    """249/250 and 999/1000 distinct problems, with the lower levels kept."""
    many = [att(i, f"p{i}", at=T0 + timedelta(minutes=i)) for i in range(1000)]
    assert ArenaBadge.PROBLEMS_250 not in problem_count_awards(many[:249])
    assert problem_count_awards(many[:250])[ArenaBadge.PROBLEMS_250] == "s0249"
    below = problem_count_awards(many[:999])
    assert ArenaBadge.PROBLEMS_1000 not in below
    assert {ArenaBadge.PROBLEMS_50, ArenaBadge.PROBLEMS_250, ArenaBadge.PROBLEMS_500} <= below.keys()
    full = problem_count_awards(many)
    assert full[ArenaBadge.PROBLEMS_1000] == "s0999"
    assert full[ArenaBadge.PROBLEMS_250] == "s0249"
