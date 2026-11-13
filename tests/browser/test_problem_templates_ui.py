#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Browser checks for the problem authoring guidelines and starters.

The modal opening on load, its language switch, and the starter swap on a
language change are all JavaScript; only a browser shows them working. These
checks are read-only: nothing is saved on the target instance.
"""

from __future__ import annotations

import pytest
from conftest import ARENA_URL, WEB_SLUG, WEB_URL, arena_login, requires_credentials, requires_web_slug, web_login
from playwright.sync_api import Page

pytestmark = requires_credentials


def _editor_value(page: Page, textarea_id: str) -> str:
    return str(page.evaluate("(id) => window.NocaStatementEditor.get(id).value()", textarea_id))


def _set_editor_value(page: Page, textarea_id: str, text: str) -> None:
    page.evaluate("([id, text]) => window.NocaStatementEditor.get(id).setValue(text)", [textarea_id, text])


def _starters(page: Page) -> dict[str, dict[str, str]]:
    return dict(page.evaluate("JSON.parse(document.getElementById('problem-template-sources').textContent)"))


def _same(left: str, right: str) -> bool:
    return left.replace("\r\n", "\n").strip() == right.replace("\r\n", "\n").strip()


def test_arena_chooser_opens_the_guidelines_and_switches_language(page: Page) -> None:
    """The modal opens on load in English, switches language, and can be reopened."""
    arena_login(page)
    page.goto(f"{ARENA_URL}/admin/problems/new", wait_until="domcontentloaded")
    page.wait_for_selector("#problem-guidelines-modal.show")

    assert page.is_visible('[data-guidelines-pane="en"]')
    assert page.is_hidden('[data-guidelines-pane="pt"]')
    page.click('label[for="guidelines-language-pt"]')
    assert page.is_visible('[data-guidelines-pane="pt"]')
    assert page.is_hidden('[data-guidelines-pane="en"]')
    assert "Diretrizes" in page.inner_text('[data-guidelines-pane="pt"]')

    page.click('#problem-guidelines-modal .modal-footer [data-bs-dismiss="modal"]')
    page.wait_for_selector("#problem-guidelines-modal", state="hidden")
    page.click('[data-bs-target="#problem-guidelines-modal"]')
    page.wait_for_selector("#problem-guidelines-modal.show")


def test_arena_starters_follow_the_statement_language_until_edited(page: Page) -> None:
    """Each field swaps language only while it still holds an unedited starter."""
    arena_login(page)
    page.goto(f"{ARENA_URL}/admin/problems/new/standard", wait_until="domcontentloaded")
    page.wait_for_selector("#problem-edit-tabs")
    starters = _starters(page)
    assert _same(_editor_value(page, "stmt-md-editor"), starters["statement"]["en"])
    assert _same(_editor_value(page, "editorial-md-editor"), starters["editorial"]["en"])

    page.click('[data-tab-value="metadata"]')
    page.select_option("#statement_language", "pt")
    assert _same(_editor_value(page, "stmt-md-editor"), starters["statement"]["pt"])
    assert _same(_editor_value(page, "editorial-md-editor"), starters["editorial"]["pt"])

    _set_editor_value(page, "stmt-md-editor", "My own statement.")
    page.select_option("#statement_language", "es")
    assert _editor_value(page, "stmt-md-editor") == "My own statement."
    assert _same(_editor_value(page, "editorial-md-editor"), starters["editorial"]["es"])

    page.select_option("#statement_language", "")
    assert _same(_editor_value(page, "editorial-md-editor"), starters["editorial"]["en"])


def test_arena_restored_draft_survives_and_still_follows_the_language(page: Page) -> None:
    """A restored draft keeps the author's text, and the swap still works on the untouched field.

    Restoring writes the textareas and fires ``change`` on the language select
    before the editors are refreshed, so this is where a swap that read the
    stale editor would overwrite the restored statement.
    """
    page.on("dialog", lambda dialog: dialog.accept())
    arena_login(page)
    page.goto(f"{ARENA_URL}/admin/problems/new/standard", wait_until="domcontentloaded")
    page.wait_for_selector("#problem-edit-tabs")
    starters = _starters(page)
    page.click('[data-tab-value="metadata"]')
    page.select_option("#statement_language", "pt")
    _set_editor_value(page, "stmt-md-editor", "Restored statement.")

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#problem-edit-tabs")
    assert _same(_editor_value(page, "stmt-md-editor"), starters["statement"]["en"])
    page.click('.noca-form-draft-notice button:has-text("Restore draft")')

    assert page.input_value("#statement_language") == "pt"
    assert page.input_value("#stmt-md-editor") == "Restored statement."
    assert _editor_value(page, "stmt-md-editor") == "Restored statement."
    assert _same(_editor_value(page, "editorial-md-editor"), starters["editorial"]["pt"])

    page.click('[data-tab-value="metadata"]')
    page.select_option("#statement_language", "es")
    assert _editor_value(page, "stmt-md-editor") == "Restored statement."
    assert _same(_editor_value(page, "editorial-md-editor"), starters["editorial"]["es"])


@requires_web_slug
def test_web_template_language_select_swaps_the_starters(page: Page) -> None:
    """Contest problems store no language, so a template-only select drives the swap."""
    web_login(page)
    page.goto(f"{WEB_URL}/c/{WEB_SLUG}/admin/problems/new/standard", wait_until="domcontentloaded")
    page.wait_for_selector("#problem-edit-tabs")
    starters = _starters(page)

    page.click('[data-tab-value="statement"]')
    page.select_option("#template_language", "es")

    assert _same(_editor_value(page, "stmt-md-editor"), starters["statement"]["es"])
    assert _same(_editor_value(page, "editorial-md-editor"), starters["editorial"]["es"])


@pytest.mark.parametrize("path", ["/admin/problems/new"])
def test_arena_guidelines_render_their_math(page: Page, path: str) -> None:
    """The guidelines go through the shared pipeline, KaTeX included."""
    arena_login(page)
    page.goto(f"{ARENA_URL}{path}", wait_until="domcontentloaded")
    page.wait_for_selector('#problem-guidelines-modal.show [data-guidelines-pane="en"] .katex')
