#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The comparator finds every deliberately introduced difference, and only those."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from scripts.badge_bench import snapshot
from scripts.badge_bench.cli import main as cli_main
from scripts.badge_bench.compare import classify_approved_watermark, compare_runs

Run = dict[str, Any]


def _badge(row_id: str, user: str, badge: str, submission: str, at: str = "2026-01-01T00:00:00+00:00") -> dict:
    return {"id": row_id, "user_id": user, "badge": badge, "submission_id": submission, "awarded_at": at}


def _note(row_id: str, user: str, source_ref: str, badges: list[str], read_at: str | None = None) -> dict:
    return {
        "id": row_id,
        "user_id": user,
        "notification_kind": "BADGE_AWARDED",
        "title": "Badges earned" if len(badges) > 1 else "Badge earned",
        "message": f"You earned {len(badges)} badges.",
        "target_url": None,
        "source_ref": source_ref,
        "context": json.dumps({"badges": badges}),
        "read_at": read_at,
        "created_at": "2026-09-30T00:00:00+00:00",
    }


def _run(new_ids: tuple[str, str, str]) -> Run:
    """A pass that kept b1, re-anchored b2, revoked b3 and inserted two badges for u2 and one for u3."""
    before = {
        "badges": [
            _badge("b1", "u1", "helloworld", "s1"),
            _badge("b2", "u1", "oneshot", "s2"),
            _badge("b3", "u1", "marathon", "s3"),
        ],
        "ratings": [{"user_id": "u1", "current_streak": "1", "longest_streak": "3", "last_ac_date": "2026-01-01"}],
        "notifications": [_note("n0", "u1", "b1", ["helloworld", "oneshot"], read_at="2026-01-02T00:00:00+00:00")],
        "cycle_state": [{"id": "singleton", "last_processed_at": None, "last_reconciled_at": None, "updated_at": "x"}],
    }
    x, y, z = new_ids
    after = copy.deepcopy(before)
    after["badges"] = [
        _badge("b1", "u1", "helloworld", "s1"),
        _badge("b2", "u1", "oneshot", "s9"),
        _badge(x, "u2", "helloworld", "s4", "2026-09-30T00:00:00+00:00"),
        _badge(y, "u2", "oneshot", "s4", "2026-09-30T00:00:00+00:00"),
        _badge(z, "u3", "helloworld", "s5", "2026-09-30T00:00:00+00:00"),
    ]
    after["ratings"][0]["current_streak"] = "2"
    after["notifications"] = copy.deepcopy(before["notifications"]) + [
        _note(f"n-{x}", "u2", min(x, y), ["helloworld", "oneshot"]),
        _note(f"n-{z}", "u3", z, ["helloworld"]),
    ]
    after["cycle_state"][0]["last_reconciled_at"] = "2026-09-30T00:00:00+00:00"
    return {"before_digest": snapshot.digest(before), "before": before, "after": after}


def test_identical_runs_have_zero_diffs_even_with_different_new_ids() -> None:
    """New rows' ids differ between runs; that alone is not a difference."""
    result = compare_runs(_run(("a1", "a2", "a3")), _run(("z1", "z2", "z3")))
    assert result["equal"], result["counts"]
    assert result["counts"] == {}


def _set_anchor(run: Run) -> None:
    run["after"]["badges"][2]["submission_id"] = "s-other"


def _drop_badge(run: Run) -> None:
    run["after"]["badges"].pop(4)
    run["after"]["notifications"].pop()


def _new_awarded_at(run: Run) -> None:
    run["after"]["badges"][0]["awarded_at"] = "2026-09-30T00:00:00+00:00"


def _reinsert_survivor(run: Run) -> None:
    run["after"]["badges"][1]["id"] = "b2-new"


def _streak(run: Run) -> None:
    run["after"]["ratings"][0]["longest_streak"] = "4"


def _message(run: Run) -> None:
    run["after"]["notifications"][1]["message"] = "Something else."


def _badge_order(run: Run) -> None:
    run["after"]["notifications"][1]["context"] = json.dumps({"badges": ["oneshot", "helloworld"]})


def _extra_notification(run: Run) -> None:
    run["after"]["notifications"].append(_note("n-extra", "u2", "a2", ["oneshot"]))


def _dangling_source_ref(run: Run) -> None:
    run["after"]["notifications"][2]["source_ref"] = "b1"


def _wrong_context(run: Run) -> None:
    run["after"]["notifications"][2]["context"] = json.dumps({"badges": ["oneshot"]})


def _delete_historical(run: Run) -> None:
    run["after"]["notifications"].pop(0)


def _modify_historical(run: Run) -> None:
    run["after"]["notifications"][0]["read_at"] = None


def _cycle(run: Run) -> None:
    run["after"]["cycle_state"][0]["last_processed_at"] = "2026-09-29T00:00:00+00:00"


@pytest.mark.parametrize(
    ("mutate", "categories"),
    [
        (_set_anchor, {"ledger"}),
        (_drop_badge, {"ledger", "notifications"}),
        (_new_awarded_at, {"identity:b", "survivor_identity"}),
        # A silent delete + reinsert also shows as an inserted row nobody was notified about.
        (_reinsert_survivor, {"identity:b", "survivor_identity", "notification_count:b"}),
        (_streak, {"ratings"}),
        (_message, {"notifications"}),
        (_badge_order, {"notifications"}),
        (_extra_notification, {"notification_count:b", "notifications"}),
        (_dangling_source_ref, {"source_ref:b"}),
        (_wrong_context, {"notification_badges:b", "notifications"}),
        (_delete_historical, {"historical_notification:b"}),
        (_modify_historical, {"historical_notification:b"}),
        (_cycle, {"cycle_state"}),
    ],
)
def test_deliberate_differences_are_detected(mutate: Callable[[Run], None], categories: set[str]) -> None:
    """Each mutation of the second run surfaces in exactly the expected categories."""
    a, b = _run(("a1", "a2", "a3")), _run(("a1", "a2", "a3"))
    mutate(b)
    result = compare_runs(a, b)
    assert not result["equal"]
    assert set(result["counts"]) == categories


def test_different_initial_states_are_not_compared() -> None:
    """A diff could come from the starting state, so the comparison stops there."""
    a, b = _run(("a1", "a2", "a3")), _run(("a1", "a2", "a3"))
    b["before"]["badges"].pop()
    b["before_digest"] = snapshot.digest(b["before"])
    result = compare_runs(a, b)
    assert set(result["counts"]) == {"initial_state"}


def test_snapshot_round_trip(tmp_path: Path) -> None:
    """Saved snapshots load back with the digest of their starting state."""
    run = _run(("a1", "a2", "a3"))
    path = tmp_path / "x.snapshot.json.gz"
    snapshot.save(path, run["before"], run["after"], {"label": "x"})
    loaded = snapshot.load(path)
    assert loaded["before_digest"] == run["before_digest"]
    assert compare_runs(loaded, run)["equal"]


# The approved watermark change (#323): a reference before it, a candidate after it.
_NOW = "2026-09-30T00:00:00+00:00"
_NEWEST_SEEN = "2026-09-29T18:00:00+00:00"  # the old rule's watermark: the newest finished_at the pass saw


def _pair(prior: str | None, candidate_watermark: str) -> tuple[Run, Run, dict[str, Any]]:
    reference, candidate = _run(("a1", "a2", "a3")), _run(("z1", "z2", "z3"))
    for run in (reference, candidate):
        run["before"]["cycle_state"][0]["last_processed_at"] = prior
        run["before_digest"] = snapshot.digest(run["before"])
    reference["after"]["cycle_state"][0]["last_processed_at"] = max(filter(None, (prior, _NEWEST_SEEN)))
    candidate["after"]["cycle_state"][0]["last_processed_at"] = candidate_watermark
    candidate["meta"] = {"now": _NOW}
    return reference, candidate, compare_runs(reference, candidate)


def test_the_approved_watermark_change_is_classified_without_hiding_the_raw_difference() -> None:
    reference, candidate, raw = _pair(None, _NOW)
    assert not raw["equal"] and raw["counts"] == {"cycle_state": 1}, "the raw comparison stays exact"
    verdict = classify_approved_watermark(reference, candidate, raw)
    assert verdict["equal_except_approved_watermark"]
    assert (verdict["cycle_state_fields"], verdict["candidate_follows_rule"]) == (["last_processed_at"], True)
    assert (verdict["reference_watermark"], verdict["expected_candidate_watermark"]) == (_NEWEST_SEEN, _NOW)


def test_a_higher_prior_watermark_is_kept_by_the_approved_rule() -> None:
    prior = "2026-10-05T00:00:00+00:00"  # later than the pass start: monotonic, so it stays
    reference, candidate, raw = _pair(prior, prior)
    assert raw["equal"], "both rules keep the higher prior: no difference at all"
    _, wrong, raw_wrong = _pair(prior, _NOW)
    verdict = classify_approved_watermark(reference, wrong, raw_wrong)
    assert not verdict["candidate_follows_rule"] and not verdict["equal_except_approved_watermark"]


def _ledger_too(run: Run) -> None:
    run["after"]["badges"][2]["submission_id"] = "s-other"


def _reconciled_too(run: Run) -> None:
    run["after"]["cycle_state"][0]["last_reconciled_at"] = "2026-09-29T00:00:00+00:00"


@pytest.mark.parametrize(
    ("candidate_watermark", "mutate", "reason"),
    [
        ("2026-09-29T23:00:00+00:00", None, "the candidate's value isn't the approved rule's"),
        (_NOW, _ledger_too, "another category differs"),
        (_NOW, _reconciled_too, "another cycle-state field differs"),
    ],
)
def test_anything_beyond_the_approved_watermark_is_not_excused(
    candidate_watermark: str, mutate: Callable[[Run], None] | None, reason: str
) -> None:
    reference, candidate, _ = _pair(None, candidate_watermark)
    if mutate is not None:
        mutate(candidate)
    raw = compare_runs(reference, candidate)
    verdict = classify_approved_watermark(reference, candidate, raw)
    assert not raw["equal"] and not verdict["equal_except_approved_watermark"], reason


def test_different_starting_states_are_never_excused() -> None:
    reference, candidate, _ = _pair(None, _NOW)
    candidate["before_digest"] = "another"
    raw = compare_runs(reference, candidate)
    verdict = classify_approved_watermark(reference, candidate, raw)
    assert verdict["other_categories"] == ["initial_state"] and not verdict["equal_except_approved_watermark"]


def test_the_compare_command_accepts_the_approved_change_only_when_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reference, candidate, _ = _pair(None, _NOW)
    paths = []
    for name, run in (("ref", reference), ("cand", candidate)):
        path = tmp_path / f"{name}.snapshot.json.gz"
        snapshot.save(path, run["before"], run["after"], run.get("meta", {"now": _NOW}))
        paths.append(str(path))
    base = ["--admin-dsn", "postgresql://bench@localhost:5432/postgres", "compare", *paths]
    assert cli_main(base) == 1, "the exact comparison is unchanged"
    assert cli_main([*base, "--approved-watermark-change"]) == 0
    printed = capsys.readouterr().out
    assert '"equal": false' in printed and '"equal_except_approved_watermark": true' in printed
