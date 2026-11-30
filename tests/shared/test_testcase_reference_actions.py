#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Changing an output-checker case's reference output on its own (issue #13).

A reference-only change carries the case's input from its parked file, so the
input bytes never change and are never read into memory. The editor accepts a
reference only as UTF-8 text without NUL bytes, on every path that stages one.
Previews keep "absent", "empty" and text apart and never cut a character.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import UploadFile

from shared.services import testcase_files
from shared.services.judgment_case_action import stage_case_action
from shared.services.problem_package.edit_swap import commit_with_edit_swap
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy
from shared.services.problem_save_errors import PendingOpsError
from shared.services.public_sample_text import load_sample_texts, read_sample_text
from shared.services.testcase_files import save_testcase_files, save_testcase_reference
from shared.services.testcase_pending_ops import (
    CaseContent,
    PendingTestCaseOps,
    reference_change_content,
    sample_output_change_content,
)
from shared.services.testcase_reference_upload import read_reference_upload, require_testcase_text
from shared.services.testcase_save_plan import CurrentCase, MissingCarriedCase
from shared.services.testcase_text_preview import (
    decode_prefix,
    read_checker_row_preview,
    read_testcase_text_preview,
)

PROBLEM_ID = "checker-problem"


class _FakeSession:
    """The calls the action path makes on a session."""

    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    async def scalar(self, _statement: object) -> int:
        """Stand in for the artifact-generation bump."""
        return 1

    async def flush(self) -> None:
        """Record a flush."""

    async def commit(self) -> None:
        """Record a commit."""
        self.committed = True

    async def rollback(self) -> None:
        """Record a rollback."""
        self.rolled_back = True


def _setup(tmp_path: Path, reference: bytes | None) -> Path:
    """Create three checker cases; case 2 gets ``reference`` (``None``: absent)."""
    root = tmp_path / "contest"
    root.mkdir(parents=True)
    save_testcase_files(PROBLEM_ID, 1, b"a-in\n", b"a-example\n", root)
    save_testcase_reference(PROBLEM_ID, 1, b"a-ref\n", root)
    save_testcase_files(PROBLEM_ID, 2, b"b-in\n" * 1000, b"b-example\n", root)
    if reference is not None:
        save_testcase_reference(PROBLEM_ID, 2, reference, root)
    save_testcase_files(PROBLEM_ID, 3, b"c-in\n", None, root)
    return root


def _current() -> list[CurrentCase]:
    return [
        CurrentCase(id="a", ordinal=1, is_sample=True),
        CurrentCase(id="b", ordinal=2, is_sample=True),
        CurrentCase(id="c", ordinal=3, is_sample=False),
    ]


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir()) if path.is_file()}


async def _act(
    root: Path,
    ops: PendingTestCaseOps,
    *,
    policy: TestCaseOutputPolicy = TestCaseOutputPolicy.OPTIONAL,
) -> tuple[_FakeSession, list[Any]]:
    session = _FakeSession()
    swap, materialized = await stage_case_action(
        cast(Any, session),
        domain="contest",
        problem_id=PROBLEM_ID,
        testcase_dir=root,
        current=_current(),
        ops=ops,
        output_policy=policy,
    )
    await commit_with_edit_swap(cast(Any, session), swap)
    return session, materialized


# ---------------------------------------------------------------------------
# carry_input through real staging
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("before", [b"old-ref\n", b"", None], ids=["present", "empty", "absent"])
@pytest.mark.parametrize("after", [b"new-ref\n", b"", None], ids=["set", "set-empty", "remove"])
async def test_a_reference_change_keeps_the_input_byte_for_byte(
    tmp_path: Path, before: bytes | None, after: bytes | None
) -> None:
    root = _setup(tmp_path, before)
    input_before = (root / PROBLEM_ID / "002.in").read_bytes()

    session, materialized = await _act(root, PendingTestCaseOps(replacements={"b": reference_change_content(after)}))

    assert session.committed
    files = _snapshot(root / PROBLEM_ID)
    assert files["002.in"] == input_before
    if after is None:
        assert "002.ref" not in files
        assert materialized[1].reference_size_bytes is None
    else:
        assert files["002.ref"] == after
        assert materialized[1].reference_size_bytes == len(after)
    assert materialized[1].input_size_bytes == len(input_before)
    # Metadata is not stated, so the row keeps its sample flag and explanation.
    assert materialized[1].plan.is_sample is True
    assert materialized[1].plan.set_explanation is False
    # Other cases are untouched.
    assert files["001.ref"] == b"a-ref\n"
    assert files["002.out"] == b"b-example\n"
    assert "003.ref" not in files


@pytest.mark.anyio
async def test_a_reference_change_normalizes_line_endings(tmp_path: Path) -> None:
    root = _setup(tmp_path, b"old\n")

    await _act(root, PendingTestCaseOps(replacements={"b": reference_change_content(b"x\r\ny\rz")}))

    assert (root / PROBLEM_ID / "002.ref").read_bytes() == b"x\ny\nz"


@pytest.mark.anyio
@pytest.mark.parametrize("policy", [TestCaseOutputPolicy.REQUIRED, TestCaseOutputPolicy.IGNORED])
async def test_a_reference_change_is_refused_outside_the_checker_policy(
    tmp_path: Path, policy: TestCaseOutputPolicy
) -> None:
    root = _setup(tmp_path, b"old\n")
    before = _snapshot(root / PROBLEM_ID)

    with pytest.raises(PendingOpsError, match="output-checker"):
        await _act(root, PendingTestCaseOps(replacements={"b": reference_change_content(b"new\n")}), policy=policy)

    assert _snapshot(root / PROBLEM_ID) == before


@pytest.mark.anyio
async def test_a_new_case_cannot_carry_an_input(tmp_path: Path) -> None:
    root = _setup(tmp_path, b"old\n")
    before = _snapshot(root / PROBLEM_ID)

    with pytest.raises(PendingOpsError, match="existing test case"):
        await _act(root, PendingTestCaseOps(added=(reference_change_content(b"new\n"),)))

    assert _snapshot(root / PROBLEM_ID) == before


@pytest.mark.anyio
async def test_replacing_only_example_output_carries_both_judging_files(tmp_path: Path) -> None:
    root = _setup(tmp_path, b"old\n")
    before = _snapshot(root / PROBLEM_ID)
    case = sample_output_change_content(b"new example\r\n")
    await _act(root, PendingTestCaseOps(replacements={"b": case}))
    assert _snapshot(root / PROBLEM_ID) == {**before, "002.out": b"new example\n"}


@pytest.mark.anyio
async def test_the_input_survives_the_copy_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A filesystem without hard links seeds staging by copy; the carry still renames."""
    root = _setup(tmp_path, b"old\n")
    input_before = (root / PROBLEM_ID / "002.in").read_bytes()

    def _no_links(_source: object, _target: object) -> None:
        raise OSError("hard links not supported")

    monkeypatch.setattr(testcase_files.os, "link", _no_links)
    monkeypatch.setattr(testcase_files, "_NO_HARDLINK_ROOTS", set())

    await _act(root, PendingTestCaseOps(replacements={"b": reference_change_content(b"new\n")}))

    assert str(root) in testcase_files._NO_HARDLINK_ROOTS
    assert (root / PROBLEM_ID / "002.in").read_bytes() == input_before
    assert (root / PROBLEM_ID / "002.ref").read_bytes() == b"new\n"


@pytest.mark.anyio
async def test_a_missing_input_refuses_and_leaves_the_case_alone(tmp_path: Path) -> None:
    root = _setup(tmp_path, b"old\n")
    (root / PROBLEM_ID / "002.in").unlink()
    before = _snapshot(root / PROBLEM_ID)

    with pytest.raises(MissingCarriedCase):
        await _act(root, PendingTestCaseOps(replacements={"b": reference_change_content(b"new\n")}))

    assert _snapshot(root / PROBLEM_ID) == before


# ---------------------------------------------------------------------------
# D6: the editor's text rule
# ---------------------------------------------------------------------------


def test_a_nul_byte_is_binary_even_in_valid_utf8() -> None:
    data = b"ok\x00ok"
    data.decode("utf-8")  # valid UTF-8 ...
    with pytest.raises(PendingOpsError, match="NUL"):  # ... and still refused
        require_testcase_text(data, "ref")


def test_malformed_utf8_is_refused() -> None:
    with pytest.raises(PendingOpsError, match="not valid UTF-8"):
        require_testcase_text(b"\xff\xfe", "ref")


@pytest.mark.parametrize("data", [b"", "héllo → ✓\n".encode(), b"plain\n"])
def test_text_references_are_accepted(data: bytes) -> None:
    require_testcase_text(data, "ref")


@pytest.mark.anyio
@pytest.mark.parametrize("bad", [b"a\x00b\n", b"\xc3("], ids=["nul", "malformed"])
async def test_staging_refuses_a_binary_checker_reference(tmp_path: Path, bad: bytes) -> None:
    """Every editor path stages through here: replacements, additions and bulk sets."""
    root = _setup(tmp_path, b"old\n")
    before = _snapshot(root / PROBLEM_ID)
    paths = [
        PendingTestCaseOps(replacements={"b": reference_change_content(bad)}),
        PendingTestCaseOps(
            replacements={"b": CaseContent(input_bytes=b"in\n", output_bytes=None, reference_bytes=bad)}
        ),
        PendingTestCaseOps(added=(CaseContent(input_bytes=b"in\n", output_bytes=None, reference_bytes=bad),)),
        PendingTestCaseOps(bulk_cases=(CaseContent(input_bytes=b"in\n", output_bytes=None, reference_bytes=bad),)),
    ]
    for ops in paths:
        with pytest.raises(PendingOpsError):
            await _act(root, ops)
        assert _snapshot(root / PROBLEM_ID) == before
    assert [path.name for path in root.iterdir() if path.name.startswith(".noca-pkg-")] == []


@pytest.mark.anyio
async def test_a_standard_expected_output_with_nul_keeps_todays_behavior(tmp_path: Path) -> None:
    root = _setup(tmp_path, b"old\n")
    save_testcase_files(PROBLEM_ID, 3, b"c-in\n", b"c-out\n", root)  # standard: every case has one
    nul = b"a\x00b\n"

    await _act(
        root,
        PendingTestCaseOps(replacements={"a": CaseContent(input_bytes=b"in\n", output_bytes=nul)}),
        policy=TestCaseOutputPolicy.REQUIRED,
    )

    assert (root / PROBLEM_ID / "001.out").read_bytes() == nul


def _upload(data: bytes) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename="ref.txt")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        (b"", b""),
        (b"1 2\r\n3\r\n", b"1 2\n3\n"),
        (b"a\rb\r", b"a\nb\n"),
        ("ação ✓\n".encode(), "ação ✓\n".encode()),
    ],
    ids=["empty", "crlf", "lone-cr", "unicode"],
)
async def test_an_upload_is_normalized(raw: bytes, stored: bytes) -> None:
    assert await read_reference_upload(_upload(raw)) == stored


@pytest.mark.anyio
async def test_an_upload_over_the_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from shared.services import testcase_reference_upload

    monkeypatch.setattr(testcase_reference_upload, "MAX_REFERENCE_UPLOAD_BYTES", 4)
    assert await read_reference_upload(_upload(b"1234")) == b"1234"
    with pytest.raises(PendingOpsError, match="exceeds"):
        await read_reference_upload(_upload(b"12345"))


@pytest.mark.anyio
@pytest.mark.parametrize("bad", [b"x\x00", b"\x80"], ids=["nul", "malformed"])
async def test_an_upload_must_be_text(bad: bytes) -> None:
    with pytest.raises(PendingOpsError):
        await read_reference_upload(_upload(bad))


# ---------------------------------------------------------------------------
# D7: bounded previews
# ---------------------------------------------------------------------------


def test_a_truncated_prefix_never_shows_half_a_character() -> None:
    data = "aé".encode()  # b"a\xc3\xa9"
    assert decode_prefix(data[:2], truncated=True) == "a"
    assert decode_prefix(data, truncated=False) == "aé"
    # Damage elsewhere is still replaced, as every preview does.
    assert decode_prefix(b"\xffa", truncated=True) == "�a"


def test_the_three_reference_states_are_distinct(tmp_path: Path) -> None:
    root = tmp_path / "contest"
    save_testcase_files(PROBLEM_ID, 1, b"in\n", None, root)
    save_testcase_reference(PROBLEM_ID, 2, b"", root)
    save_testcase_reference(PROBLEM_ID, 3, "é".encode() * 10, root)

    absent = read_testcase_text_preview(PROBLEM_ID, 1, "ref", root)
    empty = read_testcase_text_preview(PROBLEM_ID, 2, "ref", root)
    text = read_testcase_text_preview(PROBLEM_ID, 3, "ref", root, max_bytes=5)

    assert (absent.present, absent.size, absent.is_empty) == (False, None, False)
    assert (empty.present, empty.size, empty.is_empty, empty.text) == (True, 0, True, "")
    assert (text.present, text.size, text.truncated) == (True, 20, True)
    assert text.text == "éé"  # 5 bytes cut after two whole characters


def test_the_checker_row_preview_reads_both_sides(tmp_path: Path) -> None:
    root = tmp_path / "contest"
    save_testcase_files(PROBLEM_ID, 1, b"x" * 100, None, root)
    save_testcase_files(PROBLEM_ID, 2, b"in\n", b"public\n", root)
    save_testcase_reference(PROBLEM_ID, 2, b"ref\n", root)

    first = read_checker_row_preview(PROBLEM_ID, 1, root)
    second = read_checker_row_preview(PROBLEM_ID, 2, root)

    assert first.input_preview == "x" * 80
    assert first.reference.present is False
    assert (second.reference.text, second.reference.size) == ("ref\n", 4)


# ---------------------------------------------------------------------------
# Public sample text (problem pages and print views)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_checker_samples_read_only_public_output(tmp_path: Path) -> None:
    root = tmp_path / "contest"
    save_testcase_files(PROBLEM_ID, 1, b"in1\n", b"public\n", root)
    save_testcase_reference(PROBLEM_ID, 1, b"private\n", root)
    save_testcase_files(PROBLEM_ID, 2, b"in2\n", b"", root)

    texts = await load_sample_texts(PROBLEM_ID, [(1, "why"), (2, None)], root, checker=True)

    assert texts == [(1, "in1\n", "public\n", "why"), (2, "in2\n", "", None)]


@pytest.mark.parametrize("missing", ["in", "out"])
def test_a_checker_sample_requires_both_public_files(tmp_path: Path, missing: str) -> None:
    root = tmp_path / "contest"
    save_testcase_files(PROBLEM_ID, 1, b"input", b"public", root)
    save_testcase_reference(PROBLEM_ID, 1, b"private", root)
    (root / PROBLEM_ID / f"001.{missing}").unlink()
    with pytest.raises(FileNotFoundError):
        read_sample_text(PROBLEM_ID, 1, root, checker=True)
