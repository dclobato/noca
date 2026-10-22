#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Scenario presets for the synthetic badge corpus.

The scale scenarios keep users and problems below asyncpg's 32,767 bind-parameter
limit on purpose, so that they measure time and memory rather than stopping at the
first unbatched ``IN`` list. The parameter hypothesis has its own scenarios
(``users33k``, ``problems33k``). Every scenario also carries the fixture block of
``fixtures.py``, which is what guarantees that each badge family takes its granting
path at every scale.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any

# The logical "now" every run uses unless told otherwise: history ends here.
DEFAULT_NOW = datetime(2026, 9, 30, tzinfo=UTC)


@dataclass(frozen=True)
class ScenarioParams:
    """Every knob of the generator; all counts are targets the generator honours.

    Attributes:
        name: Scenario name, used in database and file names.
        submissions: Total submissions, fixtures included.
        users: Bulk users (fixture users come on top).
        problems: Bulk problems; at least 1,000 so the fixture grinder can reach
            PROBLEMS_1000.
        categories: Problem categories.
        classes: Classes; each owns ``sets_per_class`` problem sets.
        sets_per_class: Problem sets per class.
        problems_per_set: Problems linked to each set.
        languages: Language ids (at least 10, for LANGUAGES_10).
        months: Months of bulk history ending at ``DEFAULT_NOW``.
        zipf_users: Activity skew across users (heavy head, long tail).
        zipf_problems: Popularity skew across problems.
        solve_rate: Probability that an attempt session ends Accepted.
        mean_attempts: Mean attempts per session.
        extra_ac_rate: Probability of another AC on a solved pair (other language).
        pending_rate: Submissions whose judgment is still queued or judging.
        failed_rate: Submissions whose judgment FAILED.
        unjudged_rate: Submissions with no judgment row at all.
        rejudge_rate: Submissions with a superseded judgment and a newer one.
        tie_rate: Submissions with two non-superseded judgments sharing ``created_at``.
        superseded_tie_rate: Submissions with a superseded row tied at the active timestamp.
        metrics_null_rate: DONE judgments without wall time / memory.
        membership_rate: Fraction of bulk users enrolled in a class.
        removed_rate: Fraction of memberships whose latest event is REMOVED.
        set_submission_rate: Fraction of sessions of enrolled users made through a set.
        hot_user_share: Share of sessions belonging to one user.
        hot_pair_share: Share of sessions on one (user, problem) pair.
        hot_problem_share: Share of sessions on one problem, by any user.
        long_calendar_users: Users with one AC per day over ``long_calendar_days``.
        long_calendar_days: Length of those calendars.
        link_heavy_sets: Sets of one extra class, each linked to ``link_heavy_size`` problems.
        link_heavy_size: Problems per link-heavy set.
        ledger_delete_pct: Percent of primed badge rows deleted (re-inserted by the pass).
        ledger_reanchor_pct: Percent of primed rows moved to another submission.
        ledger_stale_pct: Percent of users given a badge they do not earn.
    """

    name: str
    submissions: int
    users: int
    problems: int
    categories: int = 30
    classes: int = 40
    sets_per_class: int = 5
    problems_per_set: int = 8
    languages: int = 14
    months: int = 18
    zipf_users: float = 1.1
    zipf_problems: float = 0.9
    solve_rate: float = 0.7
    mean_attempts: float = 2.2
    extra_ac_rate: float = 0.05
    pending_rate: float = 0.004
    failed_rate: float = 0.003
    unjudged_rate: float = 0.002
    rejudge_rate: float = 0.02
    tie_rate: float = 0.003
    superseded_tie_rate: float = 0.002
    metrics_null_rate: float = 0.02
    membership_rate: float = 0.3
    removed_rate: float = 0.1
    set_submission_rate: float = 0.25
    hot_user_share: float = 0.0
    hot_pair_share: float = 0.0
    hot_problem_share: float = 0.0
    long_calendar_users: int = 0
    long_calendar_days: int = 3650
    link_heavy_sets: int = 0
    link_heavy_size: int = 500
    ledger_delete_pct: int = 3
    ledger_reanchor_pct: int = 3
    ledger_stale_pct: int = 2

    def as_dict(self) -> dict[str, Any]:
        """Return the parameters as a JSON-ready mapping."""
        return asdict(self)


def _scale(name: str, submissions: int, users: int, problems: int, classes: int) -> ScenarioParams:
    return ScenarioParams(name=name, submissions=submissions, users=users, problems=problems, classes=classes)


SCENARIOS: dict[str, ScenarioParams] = {
    "coverage": ScenarioParams(name="coverage", submissions=12_000, users=150, problems=1_100, classes=6),
    "s100k": _scale("s100k", 100_000, 2_000, 1_200, 40),
    "s500k": _scale("s500k", 500_000, 10_000, 2_000, 200),
    "s1m": _scale("s1m", 1_000_000, 20_000, 3_000, 400),
    "s5m": _scale("s5m", 5_000_000, 30_000, 5_000, 600),
    # Uniform activity: the unbatched IN lists carry users *with AC events*, so a
    # Zipf head would leave most of the 40,000 users out of them.
    "users33k": ScenarioParams(
        name="users33k", submissions=400_000, users=40_000, problems=1_500, classes=400, zipf_users=0.0
    ),
    "problems33k": ScenarioParams(name="problems33k", submissions=400_000, users=4_000, problems=40_000, classes=80),
    "hot_user": replace(_scale("hot_user", 1_000_000, 20_000, 3_000, 400), hot_user_share=0.3),
    "hot_pair": replace(_scale("hot_pair", 1_000_000, 20_000, 3_000, 400), hot_pair_share=0.2),
    "hot_problem": replace(_scale("hot_problem", 1_000_000, 20_000, 3_000, 400), hot_problem_share=0.3),
    "long_calendar": replace(_scale("long_calendar", 500_000, 10_000, 2_000, 200), long_calendar_users=50),
    "many_links": replace(_scale("many_links", 500_000, 10_000, 2_000, 200), link_heavy_sets=220, link_heavy_size=500),
}


def scenario(name: str, **overrides: Any) -> ScenarioParams:
    """Return a preset, optionally with some parameters overridden.

    Raises:
        KeyError: Unknown scenario name.
    """
    base = SCENARIOS[name]
    return replace(base, **overrides) if overrides else base
