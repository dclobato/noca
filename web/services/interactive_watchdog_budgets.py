#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest case budgets, per language, for the interactive watchdog warning.

A Contest problem's per-case budget depends on the submission language: a
language override replaces the time limit and brings its own repetition count,
and a language without one falls back to the problem's limits with a single run
-- the same ``coalesce`` the judge applies. So a small base limit can hide a
7,000 ms override repeated ten times; checking only the base would miss it.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.interactive_watchdog import WatchdogBudget, case_budget_ms
from web.models.contest import Contest
from web.models.problem import Problem
from web.services.problem_service.language_limits import (
    effective_limits_for_language,
    get_language_limits_map,
    problem_fallback_limits,
)
from web.services.problem_service.queries import get_contest_languages


async def contest_case_budgets(session: AsyncSession, contest: Contest, problem: Problem) -> list[WatchdogBudget]:
    """Return the problem's case budgets for the languages the Contest accepts.

    Languages that share a budget are reported together. Overrides for languages
    the Contest does not accept are ignored, because no submission can use them.

    Args:
        session: Open Contest session.
        contest: The Contest that owns the problem.
        problem: The problem being edited.

    Returns:
        list[WatchdogBudget]: One entry per distinct budget, largest first.
    """
    languages = await get_contest_languages(session, contest)
    if not languages:
        fallback = problem_fallback_limits(problem)
        return [WatchdogBudget("all languages", case_budget_ms(fallback.time_limit_ms, fallback.repetitions))]

    overrides = await get_language_limits_map(session, problem)
    names_by_budget: dict[int, list[str]] = {}
    for language in languages:
        limits = effective_limits_for_language(problem, overrides.get(language.id))
        names_by_budget.setdefault(case_budget_ms(limits.time_limit_ms, limits.repetitions), []).append(language.name)
    return [
        WatchdogBudget(", ".join(names), budget_ms)
        for budget_ms, names in sorted(names_by_budget.items(), reverse=True)
    ]
