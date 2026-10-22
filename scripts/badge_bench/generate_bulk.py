#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Bulk entities and the bulk submission stream of the synthetic corpus.

Activity is Zipf-skewed across users (a few very active users, a long tail) and
across problems, spread uniformly over ``months`` of history so every hour, weekday
and holiday occurs. Submissions come in *attempt sessions*: a run of failed
attempts on one problem that usually ends Accepted, which is what produces the
CE->AC, WA*n->AC, TLE/RE/PE->AC and 90-second bursts the effort rules look for.
Enrolled users submit part of their sessions through their classes' sets, inside
the set windows, with some sessions pinned near ``starts_on`` and the deadline.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .generate_model import TIMEZONES, Corpus, Emitter, JudgmentRow, SubmissionRow, zipf_cumulative, zipf_pick

Row = tuple[SubmissionRow, list[JudgmentRow]]


@dataclass
class SetInfo:
    """A problem set's class, window and problems, as the session planner needs them."""

    set_id: str
    class_id: str
    starts_on: datetime | None
    deadline: datetime | None
    problems: list[str]


@dataclass
class BulkContext:
    """Per-entity facts the submission stream draws from."""

    user_ids: list[str] = field(default_factory=list)
    problem_ids: list[str] = field(default_factory=list)
    preferred_language: list[int] = field(default_factory=list)
    user_sets: dict[int, list[SetInfo]] = field(default_factory=dict)
    hard_problems: set[int] = field(default_factory=set)
    calendar_user_ids: list[str] = field(default_factory=list)


def user_row(emitter: Emitter, label: str, tz_index: int) -> tuple[object, ...]:
    """Return one ``arena_users`` row."""
    country, subdivision = TIMEZONES[tz_index]
    return (emitter.new_id(), f"Bench {label}", f"bench_{label}", f"{label}@bench.invalid", "!", country, subdivision)


def build_bulk_entities(emitter: Emitter, corpus: Corpus) -> BulkContext:
    """Create the bulk users, problems, categories, classes, memberships and sets."""
    p, rng = emitter.params, emitter.rng
    ctx = BulkContext()
    corpus.languages = [f"bench-l{index:02d}" for index in range(p.languages)]
    for index in range(p.users):
        row = user_row(emitter, f"u{index}", rng.randrange(len(TIMEZONES)))
        corpus.users.append(row)
        ctx.user_ids.append(str(row[0]))
        ctx.preferred_language.append(min(int(rng.expovariate(0.6)), p.languages - 1))
    owners = ctx.user_ids[:3]
    for index in range(p.problems):
        problem_id = emitter.new_id()
        enabled = rng.random() >= 0.05  # disabled problems still count for every badge
        corpus.problems.append((problem_id, f"Bench problem {index}", owners[index % 3], "-", "standard", enabled))
        ctx.problem_ids.append(problem_id)
        if rng.random() < 0.05:
            ctx.hard_problems.add(index)
    category_ids = [emitter.new_id() for _ in range(p.categories)]
    corpus.categories += [(cid, f"Bench category {i}", f"bench-category-{i}") for i, cid in enumerate(category_ids)]
    for index, problem_id in enumerate(ctx.problem_ids):
        # Problems 0..999 cover every category round-robin, so the fixture grinder
        # (who solves exactly those) can reach FULL_HOUSE.
        cats = {index % p.categories} if index < 1000 else set()
        if rng.random() < 0.3:
            cats.add(rng.randrange(p.categories))
        corpus.category_map += [(problem_id, category_ids[c]) for c in sorted(cats)]
    _build_classes(emitter, corpus, ctx, owners[0])
    for index in range(p.long_calendar_users):
        row = user_row(emitter, f"cal{index}", 0)
        corpus.users.append(row)
        ctx.calendar_user_ids.append(str(row[0]))
    return ctx


def _build_classes(emitter: Emitter, corpus: Corpus, ctx: BulkContext, teacher: str) -> None:
    """Create classes, their sets and links, and enrol part of the bulk users."""
    p, rng = emitter.params, emitter.rng
    span = (emitter.now - emitter.start).total_seconds()
    class_sets: list[list[SetInfo]] = []
    class_ids: list[str] = []
    heavy = 1 if p.link_heavy_sets else 0
    for index in range(p.classes + heavy):
        class_id = emitter.new_id()
        class_ids.append(class_id)
        corpus.classes.append((class_id, f"Bench class {index}", teacher, emitter.start.date(), emitter.now.date()))
        is_heavy = index == p.classes
        sets: list[SetInfo] = []
        for set_index in range(p.link_heavy_sets if is_heavy else p.sets_per_class):
            starts = emitter.start + timedelta(seconds=rng.random() * span * 0.95)
            deadline = starts + timedelta(days=rng.randint(7, 30))
            starts_on = None if rng.random() < 0.1 else starts
            deadline_at = None if rng.random() < 0.1 else deadline
            size = p.link_heavy_size if is_heavy else p.problems_per_set
            problems = [ctx.problem_ids[i] for i in rng.sample(range(len(ctx.problem_ids)), size)]
            info = SetInfo(emitter.new_id(), class_id, starts_on, deadline_at, problems)
            corpus.sets.append((info.set_id, class_id, f"Bench set {index}.{set_index}", starts_on, deadline_at))
            corpus.set_links += [(info.set_id, problem_id) for problem_id in problems]
            sets.append(info)
        class_sets.append(sets)
    joined = emitter.start.date()
    for user_index in range(len(ctx.user_ids)):
        if rng.random() >= p.membership_rate:
            continue
        picks = [rng.randrange(p.classes)] + ([rng.randrange(p.classes)] if rng.random() < 0.1 else [])
        if heavy and user_index < 50:
            picks.append(p.classes)
        for class_index in sorted(set(picks)):
            class_id = class_ids[class_index]
            corpus.memberships.append((class_id, ctx.user_ids[user_index], joined, "ACTIVE"))
            roll = rng.random()
            if roll < p.removed_rate:
                corpus.memberships.append((class_id, ctx.user_ids[user_index], joined + timedelta(days=30), "REMOVED"))
                if roll < p.removed_rate * 0.2:  # removed, then re-enrolled
                    corpus.memberships.append(
                        (class_id, ctx.user_ids[user_index], joined + timedelta(days=60), "ACTIVE")
                    )
            ctx.user_sets.setdefault(user_index, []).extend(class_sets[class_index])


def _session_time(emitter: Emitter, info: SetInfo | None) -> datetime:
    """Return a session start, inside the set window (near its edges sometimes) when given."""
    rng = emitter.rng
    if info is not None and info.starts_on is not None and info.deadline is not None:
        roll = rng.random()
        if roll < 0.05:
            return info.deadline - timedelta(seconds=rng.uniform(1, 900))
        if roll < 0.10:
            return info.starts_on + timedelta(seconds=rng.uniform(0, 86_400))
        return info.starts_on + (info.deadline - info.starts_on) * rng.random()
    return emitter.start + (emitter.now - emitter.start) * rng.random()


def bulk_submissions(emitter: Emitter, ctx: BulkContext, target: int) -> Iterator[Row]:
    """Yield exactly ``target`` bulk submissions as attempt sessions."""
    p, rng = emitter.params, emitter.rng
    users_cdf = zipf_cumulative(len(ctx.user_ids), p.zipf_users)
    problems_cdf = zipf_cumulative(len(ctx.problem_ids), p.zipf_problems)
    emitted = 0
    while emitted < target:
        roll = rng.random()
        user_index = zipf_pick(rng, users_cdf)
        problem_index = zipf_pick(rng, problems_cdf) if rng.random() < 0.6 else rng.randrange(len(ctx.problem_ids))
        if roll < p.hot_pair_share:
            user_index, problem_index = 0, 0
        elif roll < p.hot_pair_share + p.hot_user_share:
            user_index = 0
        elif roll < p.hot_pair_share + p.hot_user_share + p.hot_problem_share:
            problem_index = 0
        problem_id, set_info = ctx.problem_ids[problem_index], None
        user_sets = ctx.user_sets.get(user_index)
        if user_sets and rng.random() < p.set_submission_rate:
            set_info = user_sets[rng.randrange(len(user_sets))]
            problem_id = set_info.problems[rng.randrange(len(set_info.problems))]
        language = ctx.preferred_language[user_index] if rng.random() < 0.8 else rng.randrange(p.languages)
        solve_rate = p.solve_rate * (0.1 if problem_index in ctx.hard_problems else 1.0)
        attempts = 1 + min(int(rng.expovariate(1 / max(p.mean_attempts - 1, 0.01))), 29)
        at = _session_time(emitter, set_info)
        set_id = set_info.set_id if set_info is not None else None
        user_id = ctx.user_ids[user_index]
        for attempt in range(attempts):
            if emitted >= target:
                return
            last = attempt == attempts - 1
            verdict = "AC" if last and rng.random() < solve_rate else emitter.fail_verdict()
            yield emitter.emit(user_id, problem_id, f"bench-l{language:02d}", set_id, at, verdict)
            emitted += 1
            if last and verdict == "AC" and rng.random() < p.extra_ac_rate and emitted < target:
                other = rng.randrange(p.languages)
                yield emitter.emit(user_id, problem_id, f"bench-l{other:02d}", set_id, at + timedelta(minutes=7), "AC")
                emitted += 1
            gap = rng.uniform(15, 45) if rng.random() < 0.1 else rng.uniform(15, 1800)
            at += timedelta(seconds=gap)


def long_calendar_submissions(emitter: Emitter, ctx: BulkContext) -> Iterator[Row]:
    """Yield one Accepted submission per day over ``long_calendar_days`` for the calendar users."""
    p, rng = emitter.params, emitter.rng
    for user_id in ctx.calendar_user_ids:
        first_day = emitter.now - timedelta(days=p.long_calendar_days)
        for day in range(p.long_calendar_days):
            at = first_day.replace(hour=12) + timedelta(days=day, seconds=rng.randint(0, 3600))
            problem_id = ctx.problem_ids[rng.randrange(len(ctx.problem_ids))]
            yield emitter.emit(user_id, problem_id, "bench-l00", None, at, "AC", shape="clean")
