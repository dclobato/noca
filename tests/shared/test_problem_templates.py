#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Problem authoring templates: packaged defaults, overrides, and the unedited-starter rule."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from shared.enumerations import StatementLanguage
from shared.problem_statement_markdown import validate_editorial_content, validate_md_content
from shared.services.override_files import OverrideState
from shared.services.problem_templates import (
    ALL_TEMPLATE_KEYS,
    PACKAGED_TEMPLATE_DIR,
    FilesystemProblemTemplateSource,
    ProblemTemplate,
    ProblemTemplateError,
    ProblemTemplateKey,
    ProblemTemplateKind,
    ProblemTemplateReadError,
    baseline_marker,
    build_problem_template_registry,
    ensure_valid_problem_template_tree,
    packaged_template,
    resolve_template_language,
    unedited_template_errors,
    validate_override_tree,
)
from shared.services.problem_templates import overrides as overrides_module

STATEMENT_PT = ProblemTemplateKey(ProblemTemplateKind.STATEMENT, StatementLanguage.PT)


# ── Packaged defaults ────────────────────────────────────────────────────────


def test_every_template_ships_in_every_language() -> None:
    """Three documents in each statement language, and nothing else in the folder."""
    shipped = {path.name for path in PACKAGED_TEMPLATE_DIR.glob("*.md")}

    assert shipped == {key.filename for key in ALL_TEMPLATE_KEYS}
    assert len(ALL_TEMPLATE_KEYS) == 3 * len(StatementLanguage)


@pytest.mark.parametrize("key", ALL_TEMPLATE_KEYS, ids=str)
def test_packaged_defaults_pass_the_policy_of_their_field(key: ProblemTemplateKey) -> None:
    """A starter the field would refuse could never be saved once edited."""
    text = packaged_template(key).text
    validate = validate_md_content if key.kind is ProblemTemplateKind.STATEMENT else validate_editorial_content

    assert validate(text) == []


@pytest.mark.parametrize("language", list(StatementLanguage))
def test_starters_mark_their_sections_with_level_four_headings(language: StatementLanguage) -> None:
    """The problem page sizes its own section titles to match ``####`` headings."""
    for kind in (ProblemTemplateKind.STATEMENT, ProblemTemplateKind.EDITORIAL):
        text = packaged_template(ProblemTemplateKey(kind, language)).text
        headings = [line for line in text.splitlines() if line.startswith("#")]

        assert headings, kind
        assert all(line.startswith("#### ") for line in headings), kind


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pt", StatementLanguage.PT),
        ("ES", StatementLanguage.ES),
        ("", StatementLanguage.EN),
        (None, "en"),
        ("fr", "en"),
    ],
)
def test_language_resolution_defaults_to_english(raw: str | None, expected: str) -> None:
    """Arena's "Detect automatically" (empty) and unknown codes get the default."""
    assert resolve_template_language(raw) == expected


def test_file_names_round_trip_and_reject_strangers() -> None:
    """Only ``<kind>.<language>.md`` names a template."""
    assert ProblemTemplateKey.from_filename("statement.pt.md") == STATEMENT_PT
    for name in ("statement.fr.md", "notes.pt.md", "statement.pt.txt", "statement.md"):
        assert ProblemTemplateKey.from_filename(name) is None


# ── The registry and the unedited-starter rule ───────────────────────────────


def test_registry_serves_packaged_defaults_without_overrides() -> None:
    """With no directory configured, every template is the packaged one."""
    registry = build_problem_template_registry(None)

    assert registry.text(ProblemTemplateKind.STATEMENT, "pt") == packaged_template(STATEMENT_PT).text
    assert all(view.source == "default" for view in registry.describe())


@pytest.mark.parametrize("language", list(StatementLanguage))
def test_a_starter_is_recognized_in_any_language_despite_line_endings(language: StatementLanguage) -> None:
    """A browser submits CRLF and may drop the trailing newline; that is not an edit."""
    registry = build_problem_template_registry(None)
    text = registry.text(ProblemTemplateKind.EDITORIAL, language)
    submitted = text.replace("\n", "\r\n").strip() + "  \r\n"

    assert registry.is_boilerplate(ProblemTemplateKind.EDITORIAL, submitted)


def test_edited_or_empty_text_is_not_a_starter() -> None:
    """One changed word makes it the author's text; an empty field is not a starter either."""
    registry = build_problem_template_registry(None)
    edited = registry.text(ProblemTemplateKind.STATEMENT) + "\nA real constraint."

    assert not registry.is_boilerplate(ProblemTemplateKind.STATEMENT, edited)
    assert not registry.is_boilerplate(ProblemTemplateKind.STATEMENT, "")
    assert not registry.is_boilerplate(ProblemTemplateKind.STATEMENT, None)


def test_a_statement_starter_in_the_editorial_field_is_not_flagged() -> None:
    """Each field is compared with its own kind's starters only."""
    registry = build_problem_template_registry(None)

    assert not registry.is_boilerplate(ProblemTemplateKind.EDITORIAL, registry.text(ProblemTemplateKind.STATEMENT))


def test_unedited_template_errors_names_each_untouched_field() -> None:
    """The statement and the editorial are judged independently."""
    registry = build_problem_template_registry(None)
    statement = registry.text(ProblemTemplateKind.STATEMENT, "es")
    editorial = registry.text(ProblemTemplateKind.EDITORIAL, "pt")

    assert set(unedited_template_errors(registry, statement=statement, editorial=editorial)) == {
        ProblemTemplateKind.STATEMENT,
        ProblemTemplateKind.EDITORIAL,
    }
    assert set(unedited_template_errors(registry, statement="Mine.", editorial=editorial)) == {
        ProblemTemplateKind.EDITORIAL
    }
    assert unedited_template_errors(registry, statement=None, editorial="") == {}


# ── Overrides ────────────────────────────────────────────────────────────────


def test_a_valid_override_replaces_its_default_and_keeps_the_rest(tmp_path: Path) -> None:
    """An override is per file: a template with no file stays packaged."""
    (tmp_path / "statement.pt.md").write_text("#### Entrada\n\nNosso padrão.\n", encoding="utf-8")
    registry = build_problem_template_registry(tmp_path)

    assert registry.text(ProblemTemplateKind.STATEMENT, "pt").startswith("#### Entrada")
    assert (
        registry.text(ProblemTemplateKind.STATEMENT, "en")
        == packaged_template(ProblemTemplateKey(ProblemTemplateKind.STATEMENT, StatementLanguage.EN)).text
    )
    sources = {str(view.key): view.source for view in registry.describe()}
    assert sources["statement.pt"] == "override"
    assert sources["statement.en"] == "default"


def test_the_packaged_default_is_still_recognized_after_an_override(tmp_path: Path) -> None:
    """A starter inserted before the override was published is still a starter."""
    (tmp_path / "statement.pt.md").write_text("Outro modelo.\n", encoding="utf-8")
    registry = build_problem_template_registry(tmp_path)

    assert registry.is_boilerplate(ProblemTemplateKind.STATEMENT, packaged_template(STATEMENT_PT).text)
    assert registry.is_boilerplate(ProblemTemplateKind.STATEMENT, "Outro modelo.")


@pytest.mark.parametrize(
    ("name", "content", "reason"),
    [
        ("statement.fr.md", b"x", "not a problem template name"),
        ("statement.pt.md", b"\xff\xfe", "not valid UTF-8"),
        ("editorial.en.md", b"   \n", "empty"),
        ("statement.en.md", b"See [docs](https://example.com).", "disallowed content"),
        ("editorial.en.md", b"<b>bold</b>", "disallowed content"),
    ],
)
def test_startup_refuses_an_invalid_tree(tmp_path: Path, name: str, content: bytes, reason: str) -> None:
    """Startup fails closed, naming the file and why."""
    (tmp_path / name).write_bytes(content)

    with pytest.raises(ProblemTemplateError) as excinfo:
        ensure_valid_problem_template_tree(tmp_path)

    assert name in str(excinfo.value)
    assert reason in str(excinfo.value)


def test_links_are_allowed_in_the_editorial_and_guidelines(tmp_path: Path) -> None:
    """Those two follow the editorial policy, which accepts absolute HTTPS links."""
    for name in ("editorial.en.md", "guidelines.en.md"):
        (tmp_path / name).write_text("See [docs](https://example.com).\n", encoding="utf-8")

    assert validate_override_tree(tmp_path) == ()


def test_absent_or_disabled_overrides_are_a_normal_install(tmp_path: Path) -> None:
    """No directory configured and an empty directory both start cleanly."""
    ensure_valid_problem_template_tree(None)
    ensure_valid_problem_template_tree(tmp_path)


def test_runtime_keeps_the_last_valid_version_when_a_file_breaks(tmp_path: Path) -> None:
    """A broken edit is logged and retained around, never served."""
    path = tmp_path / "editorial.pt.md"
    path.write_text("#### Primeira versão\n", encoding="utf-8")
    source = FilesystemProblemTemplateSource(tmp_path)
    key = ProblemTemplateKey(ProblemTemplateKind.EDITORIAL, StatementLanguage.PT)
    first = source.get(key)
    assert first is not None

    path.write_text("<script>x</script>\n", encoding="utf-8")
    os.utime(path, ns=(1, 1))

    assert source.get(key) == first
    (state,) = [state for state in source.describe() if state.key == "editorial.pt"]
    assert state.active
    assert state.error is not None
    assert str(tmp_path) not in state.error


def test_deleting_an_override_reverts_to_the_default(tmp_path: Path) -> None:
    """Removing the file is how an operator undoes an override."""
    path = tmp_path / "statement.pt.md"
    path.write_text("Temporário.\n", encoding="utf-8")
    registry = build_problem_template_registry(tmp_path)
    assert registry.text(ProblemTemplateKind.STATEMENT, "pt") == "Temporário.\n"

    path.unlink()

    assert registry.text(ProblemTemplateKind.STATEMENT, "pt") == packaged_template(STATEMENT_PT).text


def test_the_baseline_marker_is_stripped_and_tracks_staleness(tmp_path: Path) -> None:
    """An exported file starts with a marker that never reaches the editor."""
    (tmp_path / "statement.pt.md").write_text(f"{baseline_marker(STATEMENT_PT)}\nAtual.\n", encoding="utf-8")
    (tmp_path / "editorial.pt.md").write_text("<!-- noca:based_on=0000000000000000 -->\nAntigo.\n", encoding="utf-8")
    registry = build_problem_template_registry(tmp_path)

    assert registry.text(ProblemTemplateKind.STATEMENT, "pt") == "Atual.\n"
    status = {str(view.key): view.baseline_status for view in registry.describe()}
    assert status["statement.pt"] == "matches"
    assert status["editorial.pt"] == "stale"


# ── Every entry of the tree is judged ────────────────────────────────────────


def test_startup_refuses_a_template_name_with_the_wrong_extension(tmp_path: Path) -> None:
    """``statement.en.txt`` was meant as an override; it must not be silently ignored."""
    (tmp_path / "statement.en.txt").write_text("Ours.\n", encoding="utf-8")

    with pytest.raises(ProblemTemplateError, match=r"statement\.en\.txt: not a problem template name"):
        ensure_valid_problem_template_tree(tmp_path)


def test_startup_refuses_a_directory_named_like_a_template(tmp_path: Path) -> None:
    """A directory would pass startup and then fail every read at runtime."""
    (tmp_path / "statement.en.md").mkdir()

    with pytest.raises(ProblemTemplateError, match=r"statement\.en\.md: not a regular file"):
        ensure_valid_problem_template_tree(tmp_path)


def test_startup_refuses_a_broken_link(tmp_path: Path) -> None:
    """A link to nothing is an override that can never be served."""
    (tmp_path / "editorial.pt.md").symlink_to(tmp_path / "missing.md")

    with pytest.raises(ProblemTemplateError, match=r"editorial\.pt\.md: not a regular file"):
        ensure_valid_problem_template_tree(tmp_path)


def test_a_link_to_a_valid_file_is_accepted(tmp_path: Path) -> None:
    """Links are followed: a deployment may keep the real files elsewhere."""
    real = tmp_path / "store"
    real.mkdir()
    (real / "ours.md").write_text("#### Entrada\n", encoding="utf-8")
    overrides_dir = tmp_path / "overrides"
    overrides_dir.mkdir()
    (overrides_dir / "statement.pt.md").symlink_to(real / "ours.md")

    assert validate_override_tree(overrides_dir) == ()


def test_hidden_entries_are_skipped(tmp_path: Path) -> None:
    """The directory lives in Git, and ``--export`` writes a hidden temporary file."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".statement.en.md.tmp").write_text("half written", encoding="utf-8")

    assert validate_override_tree(tmp_path) == ()


# ── Read failures are retried ────────────────────────────────────────────────


def test_a_read_failure_is_retried_once_the_file_is_readable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A permission fix leaves mtime, size and inode alone, so the failure must not be remembered."""
    (tmp_path / "statement.pt.md").write_text("Nosso.\n", encoding="utf-8")
    original = overrides_module.load_template_file
    failures = [ProblemTemplateReadError("cannot read the file: Permission denied")]

    def flaky_load(key: ProblemTemplateKey, path: Path) -> ProblemTemplate:
        if failures:
            raise failures.pop()
        return original(key, path)

    monkeypatch.setattr(overrides_module, "load_template_file", flaky_load)
    source = FilesystemProblemTemplateSource(tmp_path)

    assert source.get(STATEMENT_PT) is None
    assert _state(source, "statement.pt").error is not None
    template = source.get(STATEMENT_PT)
    assert template is not None
    assert template.text == "Nosso.\n"
    assert _state(source, "statement.pt").error is None


def test_invalid_content_is_not_reread_until_the_file_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a read failure is retried; a verdict on unchanged content stands."""
    (tmp_path / "statement.pt.md").write_text("<b>no</b>\n", encoding="utf-8")
    loads: list[Path] = []
    original = overrides_module.load_template_file

    def counting_load(key: ProblemTemplateKey, path: Path) -> ProblemTemplate:
        loads.append(path)
        return original(key, path)

    monkeypatch.setattr(overrides_module, "load_template_file", counting_load)
    source = FilesystemProblemTemplateSource(tmp_path)

    for _ in range(3):
        assert source.get(STATEMENT_PT) is None

    assert len(loads) == 1


def _state(source: FilesystemProblemTemplateSource, key: str) -> OverrideState:
    (state,) = [state for state in source.describe() if state.key == key]
    return state
