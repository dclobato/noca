#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The synthetic corpus is deterministic, streamed, and has the shapes the rules need."""

from __future__ import annotations

import hashlib
import types
from collections import Counter, defaultdict
from datetime import timedelta

from scripts.badge_bench.generate_load import chunked, plan_corpus
from scripts.badge_bench.generate_model import TIMEZONES
from scripts.badge_bench.scenarios import DEFAULT_NOW, SCENARIOS, scenario

SMALL = scenario("coverage", submissions=6_000, users=120)


def _digest(seed: int) -> str:
    corpus, stream = plan_corpus(SMALL, seed, DEFAULT_NOW)
    digest = hashlib.sha256(repr((corpus.users, corpus.problems, corpus.set_links, corpus.memberships)).encode())
    for submission, judgments in stream:
        digest.update(repr((submission, judgments)).encode())
    return digest.hexdigest()


def test_same_seed_same_corpus_and_other_seed_differs() -> None:
    """Runs are reproducible from the seed alone."""
    assert _digest(7) == _digest(7)
    assert _digest(7) != _digest(8)


def test_submission_count_is_exact_and_streamed() -> None:
    """The stream is lazy and yields exactly the requested submissions."""
    _, stream = plan_corpus(SMALL, 1, DEFAULT_NOW)
    assert isinstance(stream, types.GeneratorType) or hasattr(stream, "__next__")
    chunks = list(chunked(stream, size=1_000))
    assert all(len(submissions) <= 1_000 for submissions, _ in chunks)
    assert sum(len(submissions) for submissions, _ in chunks) == SMALL.submissions


def test_corpus_has_every_judgment_shape_and_time_zone() -> None:
    """Ties, superseded ties, rejudges, pending, failed and unjudged rows all occur."""
    corpus, stream = plan_corpus(SMALL, 3, DEFAULT_NOW)
    statuses: Counter[str] = Counter()
    shapes: Counter[str] = Counter()
    for _, judgments in stream:
        statuses.update(str(j[2]) for j in judgments)
        if not judgments:
            shapes["unjudged"] += 1
        live = [j for j in judgments if j[2] != "SUPERSEDED"]
        if len(live) == 2 and live[0][8] == live[1][8]:
            shapes["tie"] += 1
        superseded = [j for j in judgments if j[2] == "SUPERSEDED"]
        if superseded and live and superseded[0][8] == live[0][8]:
            shapes["superseded_tie"] += 1
        if superseded and live and superseded[0][8] < live[0][8]:
            shapes["rejudge"] += 1
    assert {"DONE", "SUPERSEDED", "FAILED"} <= set(statuses)
    assert statuses["QUEUED"] + statuses["JUDGING"] > 0
    assert all(shapes[name] > 0 for name in ("unjudged", "tie", "superseded_tie", "rejudge"))
    zones = Counter((user[5], user[6]) for user in corpus.users)
    assert set(zones) == set(TIMEZONES)


def test_activity_is_skewed_and_spread_over_months() -> None:
    """A heavy head and a long tail of users; history spans the configured months."""
    params = scenario("coverage", submissions=20_000, users=400)
    _, stream = plan_corpus(params, 5, DEFAULT_NOW)
    per_user: Counter[str] = Counter()
    times = []
    for submission, _ in stream:
        per_user[str(submission[1])] += 1
        times.append(submission[8])
    ranked = [count for _, count in per_user.most_common()]
    top = sum(ranked[: max(1, len(ranked) // 20)])
    assert top / sum(ranked) > 0.3  # top 5% of users hold >30% of submissions
    assert ranked[-1] < 10  # and a long tail exists
    assert max(times) - min(times) > timedelta(days=30 * (params.months - 2))


def test_fixtures_hit_rule_boundaries() -> None:
    """Fixture histories sit exactly on the boundaries the rules compare against."""
    corpus, stream = plan_corpus(SMALL, 1, DEFAULT_NOW)
    labels = {str(user[0]): str(user[2]) for user in corpus.users}
    history: dict[str, list[tuple[object, ...]]] = defaultdict(list)
    for submission, judgments in stream:
        label = labels[str(submission[1])]
        if label.startswith("bench_fx_"):
            history[label].append((submission[8], judgments[0][4] if judgments else None))
    hat_yes = sorted(at for at, _ in history["bench_fx_hat_yes"])
    hat_no = sorted(at for at, _ in history["bench_fx_hat_no"])
    assert hat_yes[-1] - hat_yes[0] == timedelta(hours=24)
    assert hat_no[-1] - hat_no[0] == timedelta(hours=24, seconds=1)
    comeback = sorted(at for at, _ in history["bench_fx_cb_yes"])
    assert comeback[1] - comeback[0] == timedelta(hours=720)
    assert [v for _, v in history["bench_fx_ns_yes"]].count("WA") == 10
    assert [v for _, v in history["bench_fx_ns_no"]].count("WA") == 9
    assert len({at.date() for at, _ in history["bench_fx_grinder"]}) >= 365
    assert len(history["bench_fx_grinder"]) == 1_000


def test_hot_scenarios_concentrate_activity() -> None:
    """The concentration knobs put the requested share on one pair."""
    params = scenario("coverage", submissions=20_000, users=200, hot_pair_share=0.3)
    _, stream = plan_corpus(params, 2, DEFAULT_NOW)
    pairs = Counter((str(s[1]), str(s[2])) for s, _ in stream)
    (_, top), *_ = pairs.most_common(1)
    assert top > 0.2 * params.submissions


def test_scale_scenarios_stay_below_the_parameter_limit() -> None:
    """Only the dedicated scenarios cross 32,767 users or problems."""
    crossing = {name for name, p in SCENARIOS.items() if p.users > 32_767 or p.problems > 32_767}
    assert crossing == {"users33k", "problems33k"}
