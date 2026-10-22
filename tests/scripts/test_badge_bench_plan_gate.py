#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The page access gate: only page-derived, page-bounded work passes (#322).

The plans are ``EXPLAIN (ANALYZE, FORMAT JSON)`` shapes. The whole-table index
scan is the node the C6 diagnostics recorded on ``s5m`` (an ordered scan of
``ix_arena_submission_judgments_submission_id`` with no condition, about five
million rows), transcribed from their text form. The review cases of comment 2898
are here: a key condition that restricts nothing followed by heavy filtering, a
small result from outside the page, and their bitmap/recheck equivalents.
"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.badge_bench.pages import evaluate
from scripts.badge_bench.plan_gate import ROUNDING, Page, gate, spills, summary

USERS = frozenset({"u1", "u2", "u3"})
SUBMISSIONS = frozenset({"s1", "s2", "s3", "s4"})
PAGE = Page(USERS, SUBMISSIONS, {"arena_submissions": 4, "arena_submission_judgments": 5})


def _plan(*nodes: dict[str, Any]) -> dict[str, Any]:
    """Wrap nodes under a join, as one EXPLAIN JSON root."""
    top = {"Node Type": "Nested Loop", "Actual Rows": 4.0, "Actual Loops": 1, "Plans": list(nodes)}
    return {"Plan": top, "Execution Time": 12.5}


def _scan(node: str, table: str, rows: float, loops: int = 1, **extra: Any) -> dict[str, Any]:
    alias = extra.pop("Alias", table)
    return {
        "Node Type": node,
        "Relation Name": table,
        "Alias": alias,
        "Actual Rows": rows,
        "Actual Loops": loops,
        **extra,
    }


def _unnest(call: str, alias: str = "p", output: str = "p.user_id", rows: float = 3.0) -> dict[str, Any]:
    """A Function Scan of ``unnest``, as ``EXPLAIN (VERBOSE, FORMAT JSON)`` shows it."""
    return {
        "Node Type": "Function Scan",
        "Function Name": "unnest",
        "Function Call": call,
        "Alias": alias,
        "Output": [output],
        "Actual Rows": rows,
        "Actual Loops": 1,
    }


SOURCE = _unnest("unnest('{u1,u2,u3}'::character varying[])")
SUBS_FROM_SOURCE = _scan(
    "Index Scan",
    "arena_submissions",
    1.33,
    3,
    Alias="s",
    **{
        "Index Name": "ix_arena_submissions_user_created_at",
        "Index Cond": "((s.user_id)::text = (p.user_id)::text)",
        "Output": ["s.id", "s.user_id", "s.created_at"],
    },
)
JUDGMENTS_FROM_SUBS = _scan(
    "Index Scan",
    "arena_submission_judgments",
    1.25,
    4,
    Alias="j",
    **{
        "Index Name": "ix_arena_submission_judgments_submission_id",
        "Index Cond": "((submission_id)::text = (s.id)::text)",
        "Filter": "((status)::text <> 'SUPERSEDED'::text)",
        "Rows Removed by Filter": 0,
    },
)
SUBS_LITERAL = _scan(
    "Index Scan",
    "arena_submissions",
    4.0,
    **{"Index Name": "ix_arena_submissions_user_id", "Index Cond": "((user_id)::text = ANY ('{u1,u2,u3}'::text[]))"},
)


def test_page_derived_correlated_scans_pass() -> None:
    assert gate(_plan(SOURCE, SUBS_FROM_SOURCE, JUDGMENTS_FROM_SUBS), PAGE) == []


def test_a_literal_list_of_page_users_passes() -> None:
    assert gate(_plan(SUBS_LITERAL), PAGE) == []


@pytest.mark.parametrize(
    "condition",
    [
        "((user_id)::text >= 'u1'::text)",
        "((user_id)::text <= 'u3'::text)",
        "((user_id)::text = ANY (('{u1}'::text[] || '{intruder}'::text[])))",
        "((user_id)::text <> 'intruder'::text)",
        "((user_id)::text = ANY ('{u1,u2}'::text[]) IS NOT FALSE)",
    ],
)
def test_only_an_exact_equality_shape_restricts(condition: str) -> None:
    """Review 2911: a matching fragment (``= '...'`` inside ``>=``, a widened array) proves nothing."""
    scan = _scan("Index Scan", "arena_submissions", 1.0, **{"Index Cond": condition})
    assert gate(_plan(scan), PAGE) == ["Index Scan on arena_submissions: no page-derived equality on user_id"]


@pytest.mark.parametrize(
    "condition",
    [
        "((user_id)::text >= ($1)::text)",
        "((user_id)::text = ANY ((($1)::text[] || '{intruder}'::text[])))",
        "((user_id)::text = ANY ((ARRAY[($1)::character varying] || ARRAY[($2)::character varying])))",
    ],
)
def test_bound_parameter_forms_need_the_exact_shape_too(condition: str) -> None:
    page = Page(USERS, SUBMISSIONS, PAGE.rows, {"$1": "u1", "$2": "u2"})
    scan = _scan("Index Scan", "arena_submissions", 1.0, **{"Index Cond": condition})
    assert gate(_plan(scan), page) == ["Index Scan on arena_submissions: no page-derived equality on user_id"]


def test_generic_plan_parameters_pass_only_with_page_values() -> None:
    scan = _scan(
        "Index Scan",
        "arena_submissions",
        4.0,
        **{"Index Cond": "((user_id)::text = ANY (ARRAY[($1)::character varying, ($2)::character varying]))"},
    )
    on_page = Page(USERS, SUBMISSIONS, PAGE.rows, {"$1": "u1", "$2": "u2"})
    off_page = Page(USERS, SUBMISSIONS, PAGE.rows, {"$1": "u1", "$2": "intruder"})
    assert gate(_plan(scan), on_page) == []
    assert gate(_plan(scan), off_page) == ["Index Scan on arena_submissions: no page-derived equality on user_id"]
    assert gate(_plan(scan), PAGE) != []  # parameters without their bound values prove nothing


def test_the_c6_whole_table_index_scan_fails() -> None:
    whole = _scan(
        "Index Scan",
        "arena_submission_judgments",
        4_989_859.0,
        **{"Index Name": "ix_arena_submission_judgments_submission_id"},
    )
    reasons = gate(_plan(SUBS_LITERAL, whole), PAGE)
    assert any("no page-derived equality on submission_id" in reason for reason in reasons)
    assert any("4,989,859 rows" in reason for reason in reasons)


def test_a_broad_key_condition_with_heavy_filtering_fails() -> None:
    """Review 2898's reproduction: five rows returned, a million examined."""
    scan = _scan(
        "Index Scan",
        "arena_submission_judgments",
        5.0,
        **{
            "Index Cond": "(submission_id IS NOT NULL)",
            "Filter": "((final_verdict)::text = 'AC'::text)",
            "Rows Removed by Filter": 1_000_000,
        },
    )
    reasons = gate(_plan(SUBS_LITERAL, scan), PAGE)
    assert any("no page-derived equality on submission_id" in reason for reason in reasons)
    assert any("examined at least 1,000,004 rows" in reason for reason in reasons)


def test_a_bitmap_scan_with_heavy_recheck_fails() -> None:
    child = {"Node Type": "Bitmap Index Scan", "Index Name": "ix_x", "Index Cond": "(submission_id IS NOT NULL)"}
    scan = _scan(
        "Bitmap Heap Scan",
        "arena_submission_judgments",
        5.0,
        Plans=[child],
        **{"Recheck Cond": "(submission_id IS NOT NULL)", "Rows Removed by Index Recheck": 800_000},
    )
    reasons = gate(_plan(SUBS_LITERAL, scan), PAGE)
    assert any("no page-derived equality" in reason for reason in reasons)
    assert any("examined at least" in reason for reason in reasons)


@pytest.mark.parametrize(
    "condition",
    [
        "((user_id)::text = 'intruder'::text)",
        "((user_id)::text = ANY ('{u1,intruder}'::text[]))",
        "((user_id)::text = (other.user_id)::text)",
    ],
)
def test_a_small_result_from_outside_the_page_fails(condition: str) -> None:
    scan = _scan("Index Scan", "arena_submissions", 1.0, **{"Index Cond": condition})
    assert gate(_plan(SOURCE, scan), PAGE) == ["Index Scan on arena_submissions: no page-derived equality on user_id"]


def test_a_bound_array_source_of_exactly_the_page_passes() -> None:
    source = _unnest("unnest($1)")
    exact = Page(USERS, SUBMISSIONS, PAGE.rows, {"$1": ["u3", "u1", "u2"]})
    widened = Page(USERS, SUBMISSIONS, PAGE.rows, {"$1": ["u1", "u2", "intruder"]})
    assert gate(_plan(source, SUBS_FROM_SOURCE, JUDGMENTS_FROM_SUBS), exact) == []
    assert gate(_plan(source, SUBS_FROM_SOURCE), widened) != []
    assert gate(_plan(source, SUBS_FROM_SOURCE), PAGE) != []  # nothing bound: unprovable


@pytest.mark.parametrize(
    "source",
    [
        _unnest("unnest('{x1,x2,x3}'::character varying[])"),  # same size, off the page
        _unnest("unnest('{u1,u2,u3}'::character varying[])", output="p.other"),  # another output column
        _unnest("unnest('{u1,u2,u3}'::character varying[])", rows=2.0),  # did not return the page
        _unnest("generate_series(1, 3)"),
        {**_unnest("unnest('{u1,u2,u3}'::character varying[])"), "Actual Loops": 2},
        {"Node Type": "Values Scan", "Alias": "p", "Output": ["p.user_id"], "Actual Rows": 3.0, "Actual Loops": 1},
    ],
)
def test_a_source_is_proven_by_its_values_and_column_not_its_size(source: dict[str, Any]) -> None:
    """Review 2911: a source of the right size returning other users, or another column, proves nothing."""
    (reason,) = gate(_plan(source, SUBS_FROM_SOURCE), PAGE)
    assert reason.endswith("no page-derived equality on user_id")


def test_a_reference_to_another_column_of_the_source_fails() -> None:
    wrong = {**SUBS_FROM_SOURCE, "Index Cond": "((s.user_id)::text = (p.wrong_column)::text)"}
    (reason,) = gate(_plan(SOURCE, wrong), PAGE)
    assert reason.endswith("no page-derived equality on user_id")


def test_judgments_cannot_follow_a_source_of_user_ids() -> None:
    by_user = {**JUDGMENTS_FROM_SUBS, "Index Cond": "((submission_id)::text = (p.user_id)::text)"}
    reasons = gate(_plan(SOURCE, SUBS_FROM_SOURCE, by_user), PAGE)
    assert reasons == [
        "Index Scan on arena_submission_judgments using ix_arena_submission_judgments_submission_id: "
        "no page-derived equality on submission_id"
    ]


@pytest.mark.parametrize(
    "outputs",
    [
        ["s.id", "s.created_at"],  # the child's order
        ["s.created_at", "s.id"],  # reordered
        ["s.id"],  # pruned
    ],
)
def test_a_reference_through_a_subquery_scan_is_never_proof(outputs: list[str]) -> None:
    """Review 2913 (F12): a subquery's outputs don't map to its child's by position, so nothing is traced."""
    inner = {**SUBS_FROM_SOURCE, "Alias": "arena_submissions"}
    inner["Index Cond"] = "((arena_submissions.user_id)::text = (p.user_id)::text)"
    inner["Output"] = ["arena_submissions.id", "arena_submissions.created_at"]
    wrapped = {"Node Type": "Subquery Scan", "Alias": "s", "Output": outputs, "Plans": [inner]}
    through = {**JUDGMENTS_FROM_SUBS, "Index Cond": "((submission_id)::text = (s.id)::text)"}
    (reason,) = gate(_plan(SOURCE, wrapped, through), PAGE)
    assert reason.endswith("no page-derived equality on submission_id")
    direct = {**JUDGMENTS_FROM_SUBS, "Index Cond": "((submission_id)::text = (arena_submissions.id)::text)"}
    assert gate(_plan(SOURCE, wrapped, direct), PAGE) == []  # the scan's own id still is


def test_judgments_may_follow_only_a_submissions_scan_that_passed() -> None:
    off_page = {**SUBS_FROM_SOURCE, "Index Cond": "((user_id)::text = (other.user_id)::text)"}
    reasons = gate(_plan(SOURCE, off_page, JUDGMENTS_FROM_SUBS), PAGE)
    assert any("on arena_submission_judgments" in reason and "page-derived" in reason for reason in reasons)


def test_an_or_in_the_condition_fails() -> None:
    scan = {**SUBS_LITERAL, "Index Cond": "(((user_id)::text = 'u1'::text) OR ((user_id)::text = 'x'::text))"}
    (reason,) = gate(_plan(scan), PAGE)
    assert "an OR" in reason


def test_more_correlated_loops_than_page_keys_fail() -> None:
    scan = {**SUBS_FROM_SOURCE, "Actual Loops": 9, "Actual Rows": 0.44}
    reasons = gate(_plan(SOURCE, scan), PAGE)
    assert any("9 loops for 3 page keys" in reason for reason in reasons)


@pytest.mark.parametrize("parallel", [False, True])
def test_a_sequential_scan_fails_parallel_or_not(parallel: bool) -> None:
    scan = _scan("Seq Scan", "arena_submissions", 1.33, 3, **{"Parallel Aware": parallel})
    assert gate(_plan(scan), PAGE) == ["Seq Scan on arena_submissions: sequential scan"]


def test_rounding_of_the_per_loop_average_is_allowed_and_no_more() -> None:
    # 2 submissions over 3 loops average 0.667, printed 0.67: rows x loops reads 2.01.
    page = Page(USERS, SUBMISSIONS, {**PAGE.rows, "arena_submissions": 2})
    rounded_up = {**SUBS_FROM_SOURCE, "Actual Rows": 0.67}
    assert gate(_plan(SOURCE, rounded_up), page) == []  # 2.01 <= 2 + 0.005 x 3
    assert pytest.approx(2.015) == 2 + ROUNDING * 3
    too_many = {**SUBS_FROM_SOURCE, "Actual Rows": 0.68}  # 2.04: at least 2.025 rows, past the page
    assert gate(_plan(SOURCE, too_many), page) != []


def test_each_removed_counter_takes_its_own_rounding() -> None:
    """Review 2911 (F11): 10 returned, 6 filtered and 6 rechecked over 10 loops print as 1, 1 and 1."""
    scan = {
        **SUBS_FROM_SOURCE,
        "Actual Rows": 1.0,
        "Actual Loops": 3,
        "Rows Removed by Filter": 1,
        "Rows Removed by Index Recheck": 1,
    }
    # (1 - 0.005 + 1 - 0.5 + 1 - 0.5) x 3 = 5.985 rows examined at least.
    exact = Page(USERS, SUBMISSIONS, {**PAGE.rows, "arena_submissions": 6})
    assert gate(_plan(SOURCE, scan), exact) == []
    tight = Page(USERS, SUBMISSIONS, {**PAGE.rows, "arena_submissions": 5})
    assert any("examined at least 6 rows" in reason for reason in gate(_plan(SOURCE, scan), tight))


def test_other_tables_are_not_gated() -> None:
    other = _scan("Seq Scan", "arena_problem_set_problems", 24_006.0)
    assert gate(_plan(SUBS_LITERAL, other), PAGE) == []


def test_spills_and_long_conditions_are_recorded() -> None:
    long_cond = "((user_id)::text = ANY ('{" + ",".join(["u1"] * 200) + "}'::text[]))"
    sort = {"Node Type": "Sort", "Sort Method": "external merge", "Sort Space Type": "Disk", "Sort Space Used": 23104}
    hashed = {"Node Type": "Hash", "Hash Batches": 16}
    scan = {**SUBS_LITERAL, "Index Cond": long_cond}
    plan = _plan(sort, hashed, scan)
    assert spills(plan) == ["Sort external merge 23104 kB", "Hash 16 batches"]
    record = summary(plan, PAGE)
    assert record["gate"] == "pass"
    assert record["scans"][0]["condition"].endswith(f"({len(long_cond):,} chars)")


def _page(index: int, prepared: str | None, literal: str = "pass") -> dict[str, Any]:
    page: dict[str, Any] = {"index": index, "first_user": "a", "last_user": "b", "users": 3, "page_rows": PAGE.rows}
    page["literal"] = {"regime": "literal", "gate": literal}
    if prepared is not None:
        page["prepared"] = {"regime": "generic", "gate": prepared}
    return page


def _folded(*pages: dict[str, Any], expected: int | None = None, done: bool = True, error: Any = None) -> dict:
    return {"meta": {"pages": expected or len(pages)}, "pages": list(pages), "done": done, "error": error}


def test_the_run_passes_only_when_every_prepared_plan_passed() -> None:
    assert evaluate(_folded(_page(0, "pass"), _page(1, "pass")), "ok")["gate"] == "pass"
    assert evaluate(_folded(_page(0, "pass"), _page(1, "fail")), "ok")["gate"] == "fail"


def test_a_passing_literal_plan_does_not_stand_in_for_the_prepared_one() -> None:
    result = evaluate(_folded(_page(0, None, literal="pass")), "ok")
    assert result["gate"] == "fail"
    assert result["pages_failing"] == [0]


@pytest.mark.parametrize(
    ("folded", "outcome"),
    [
        (_folded(_page(0, "pass"), expected=2), "ok"),  # a page missing
        (_folded(_page(0, "pass"), done=False), "ok"),  # no done line
        (_folded(_page(0, "pass"), error={"error": "boom"}), "ok"),  # an explicit error record
        (_folded(_page(0, "pass")), "error"),  # the child failed
        (_folded(_page(0, "pass")), "timeout"),
    ],
)
def test_an_unsuccessful_child_is_partial_and_fails(folded: dict, outcome: str) -> None:
    result = evaluate(folded, outcome)
    assert (result["complete"], result["partial"], result["gate"]) == (False, True, "fail")
