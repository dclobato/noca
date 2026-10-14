#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the full-source diff between consecutive attempts (#299).

Covers arena.services.source_evolution_diff: line splitting, insertions,
removals, replacements, whitespace sensitivity, terminator normalization, the
final line break, the 32 KiB cap and the matching budget.
"""

from __future__ import annotations

import time

from arena.services.source_evolution_diff import (
    MAX_DIFF_SOURCE_BYTES,
    SourceDiff,
    build_source_diff,
    plain_blocks,
    split_source_lines,
)


def _render(diff: SourceDiff) -> list[str]:
    """Flatten a diff to ``"<mark><number>:<text>"`` rows for compact assertions."""
    rows: list[str] = []
    for block in diff.blocks:
        for line in block.lines:
            mark = "-" if block.removed else ("+" if line.added else " ")
            rows.append(f"{mark}{line.number}:{line.text}")
    return rows


def _current_text(diff: SourceDiff) -> list[str]:
    return [line.text for block in diff.blocks if not block.removed for line in block.lines]


def test_split_treats_the_three_terminators_alike() -> None:
    assert split_source_lines("a\r\nb\rc\nd") == (["a", "b", "c", "d"], False)
    assert split_source_lines("a\n") == (["a"], True)
    assert split_source_lines("") == ([], False)
    assert split_source_lines("\n") == ([""], True)


def test_split_keeps_form_feeds_and_unicode_separators_inside_a_line() -> None:
    assert split_source_lines("a\x0cb\u2028c\n") == (["a\x0cb\u2028c"], True)


def test_plain_blocks_number_every_line_and_flag_none() -> None:
    (block,) = plain_blocks("x\n\ny")
    assert not block.removed
    assert [(line.number, line.text, line.added) for line in block.lines] == [
        (1, "x", False),
        (2, "", False),
        (3, "y", False),
    ]
    assert plain_blocks("") == ()


def test_insertion_marks_only_the_new_line_and_keeps_numbering_continuous() -> None:
    diff = build_source_diff("a\nb\nc\n", "a\nb\nnew\nc\n")
    assert diff.status == "changed"
    assert _render(diff) == [" 1:a", " 2:b", "+3:new", " 4:c"]
    assert (diff.added_lines, diff.removed_lines) == (1, 0)


def test_removal_is_shown_in_place_with_the_previous_numbering() -> None:
    diff = build_source_diff("a\nb\nc\nd\n", "a\nd\n")
    assert _render(diff) == [" 1:a", "-2:b", "-3:c", " 2:d"]
    assert (diff.added_lines, diff.removed_lines) == (0, 2)
    assert [block.removed for block in diff.blocks] == [False, True, False]


def test_replacement_shows_the_old_lines_before_the_new_ones() -> None:
    diff = build_source_diff("read()\nif a > b:\n    go()\n", "read()\nif a >= b:\n    go()\n")
    assert _render(diff) == [" 1:read()", "-2:if a > b:", "+2:if a >= b:", " 3:    go()"]
    assert (diff.added_lines, diff.removed_lines) == (1, 1)


def test_changes_at_both_ends_and_in_the_middle() -> None:
    diff = build_source_diff("old-first\nk1\nmid\nk2\nold-last", "new-first\nk1\nk2\nnew-last\nextra")
    assert _render(diff) == [
        "-1:old-first",
        "+1:new-first",
        " 2:k1",
        "-3:mid",
        " 3:k2",
        "-5:old-last",
        "+4:new-last",
        "+5:extra",
    ]


def test_the_current_source_is_always_complete() -> None:
    previous = "\n".join(f"line {i}" for i in range(60))
    current = "\n".join(f"line {i}" if i % 7 else f"edited {i}" for i in range(60))
    diff = build_source_diff(previous, current)
    assert _current_text(diff) == current.split("\n")
    numbers = [line.number for block in diff.blocks if not block.removed for line in block.lines]
    assert numbers == list(range(1, 61))


def test_indentation_and_inner_spacing_are_differences() -> None:
    diff = build_source_diff("if x:\n    y = 1\n", "if x:\n\ty = 1\n")
    assert _render(diff) == [" 1:if x:", "-2:    y = 1", "+2:\ty = 1"]
    assert build_source_diff("a = 1 \n", "a = 1\n").status == "changed"


def test_identical_resubmission_is_unchanged() -> None:
    diff = build_source_diff("a\r\nb\r\n", "a\r\nb\r\n")
    assert diff.status == "unchanged"
    assert _render(diff) == [" 1:a", " 2:b"]
    assert diff.final_newline is None


def test_only_line_terminators_differ() -> None:
    for previous, current in (("a\r\nb\r\n", "a\nb\n"), ("a\rb", "a\nb"), ("a\nb\n", "a\r\nb\r")):
        diff = build_source_diff(previous, current)
        assert diff.status == "unchanged_line_endings", (previous, current)
        assert _render(diff) == [" 1:a", " 2:b"]
        assert (diff.added_lines, diff.removed_lines, diff.final_newline) == (0, 0, None)


def test_only_the_final_line_break_differs() -> None:
    added = build_source_diff("a\nb", "a\nb\n")
    assert (added.status, added.final_newline) == ("changed", "added")
    assert _render(added) == [" 1:a", " 2:b"]
    removed = build_source_diff("a\r\nb\r\n", "a\nb")
    assert (removed.status, removed.final_newline) == ("changed", "removed")


def test_final_line_break_change_is_reported_alongside_line_changes() -> None:
    diff = build_source_diff("a\nb\n", "a\nc")
    assert _render(diff) == [" 1:a", "-2:b", "+2:c"]
    assert diff.final_newline == "removed"


def test_from_and_to_an_empty_source() -> None:
    assert _render(build_source_diff("", "a\nb")) == ["+1:a", "+2:b"]
    emptied = build_source_diff("a\nb", "")
    assert _render(emptied) == ["-1:a", "-2:b"]
    assert [block.removed for block in emptied.blocks] == [True]


def test_markup_is_kept_as_plain_text() -> None:
    diff = build_source_diff("x", "<script>alert(1)</script>")
    assert _render(diff) == ["-1:x", "+1:<script>alert(1)</script>"]


def test_a_source_at_the_limit_is_compared_and_one_byte_over_is_not() -> None:
    at_limit = "a" * MAX_DIFF_SOURCE_BYTES
    over_limit = at_limit + "a"
    assert build_source_diff("b", at_limit).status == "changed"
    assert build_source_diff(at_limit, "b").status == "changed"
    for previous, current in (("b", over_limit), (over_limit, "b"), (over_limit, over_limit)):
        diff = build_source_diff(previous, current)
        assert diff.status == "too_large"
        assert not diff.compared
        assert _current_text(diff) == [current]


def test_the_limit_counts_utf8_bytes_not_characters() -> None:
    # "é" is two bytes: half the limit in characters is exactly the limit in bytes.
    at_limit = "é" * (MAX_DIFF_SOURCE_BYTES // 2)
    assert build_source_diff("x", at_limit).status == "changed"
    assert build_source_diff("x", at_limit + "é").status == "too_large"
    assert len(at_limit + "é") < MAX_DIFF_SOURCE_BYTES


def test_the_limit_is_measured_before_normalizing_terminators() -> None:
    # 16385 CRLF pairs are 32770 bytes stored, although only 16385 once normalized.
    source = "\r\n" * (MAX_DIFF_SOURCE_BYTES // 2 + 1)
    assert build_source_diff("x", source).status == "too_large"


def test_repetitive_sources_are_abandoned_quickly_and_shown_in_full() -> None:
    previous = "\n".join("}" if i % 2 else f"if (a{i}) {{" for i in range(4000))
    current = "\n".join("}" if i % 2 else f"if (b{i}) {{" for i in range(4000))
    started = time.perf_counter()
    diff = build_source_diff(previous, current)
    elapsed = time.perf_counter() - started
    assert diff.status == "too_repetitive"
    assert not diff.compared
    assert _current_text(diff) == current.split("\n")
    assert all(not line.added for block in diff.blocks for line in block.lines)
    assert elapsed < 10


def test_repeated_lines_around_a_small_change_are_still_compared() -> None:
    # The shared leading and trailing lines never reach the matcher, so heavy
    # repetition outside the edited region costs nothing.
    body = "\n".join(["x = 0"] * 2500)
    diff = build_source_diff(f"{body}\nold\n{body}", f"{body}\nnew\n{body}")
    assert diff.status == "changed"
    assert (diff.added_lines, diff.removed_lines) == (1, 1)
    changed = [line for block in diff.blocks for line in block.lines if line.added]
    assert [(line.number, line.text) for line in changed] == [(2501, "new")]
