/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 Daniel Correa Lobato <daniel@lobato.org>
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 */

/**
 * Problem detail Ace source-code editor.
 *
 * Mounts a self-hosted Ace editor on top of the hidden #code-area textarea so
 * the plain-POST submit form keeps working.  Syntax highlighting tracks the
 * language chosen in #language-select; changing the language asks for
 * confirmation before re-applying the new Ace mode, and reverts the combobox
 * when the user cancels.  When the change is confirmed (and on initial load
 * with no prefilled source) the editor is filled with the selected language's
 * default starter stub.
 *
 * "Upload file" reads a source file into the editor (rules in
 * `problem-code-upload.js`), asking first when the editor holds more than the
 * starter stub, and selects the language the file's extension implies.
 */

document.addEventListener("DOMContentLoaded", function () {
  "use strict";

  if (typeof ace === "undefined") {
    return;
  }

  const editorEl = document.getElementById("code-editor");
  const codeArea = document.getElementById("code-area");
  const langSelect = document.getElementById("language-select");

  if (!editorEl || !codeArea || !langSelect) {
    return;
  }

  // Lazily load Ace mode/theme modules from the local vendor folder.
  const basePath = editorEl.dataset.aceBase;
  if (basePath) {
    ace.config.set("basePath", basePath);
  }
  ace.config.set("useWorker", false);

  const editor = ace.edit(editorEl);
  editor.setOptions({
    showFoldWidgets: true,
    displayIndentGuides: true,
  });

  // Track the page theme (data-bs-theme on <html>) so the editor is legible in
  // dark mode. github/github_dark pair with the shared light/dark palette.
  const aceThemeForPage = function () {
    return document.documentElement.getAttribute("data-bs-theme") === "dark"
      ? "ace/theme/github_dark"
      : "ace/theme/github";
  };
  editor.setTheme(aceThemeForPage());
  // The footer toggle flips data-bs-theme on <html>; re-theme the editor live.
  const themeObserver = new MutationObserver(function () {
    editor.setTheme(aceThemeForPage());
  });
  themeObserver.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["data-bs-theme"],
  });

  const selectedOption = function () {
    return langSelect.options[langSelect.selectedIndex] || null;
  };

  const modeForSelectedOption = function () {
    const option = selectedOption();
    return option ? option.dataset.aceMode || "text" : "text";
  };

  const stubForSelectedOption = function () {
    const option = selectedOption();
    return option ? option.dataset.stub || "" : "";
  };

  const applyMode = function (mode) {
    editor.session.setMode("ace/mode/" + mode);
  };

  // Seed the editor: prefilled source (e.g. "continue submission") wins;
  // otherwise start from the selected language's default stub.
  editor.session.setValue(codeArea.value || stubForSelectedOption(), -1);

  // Initial highlighting + keep the hidden textarea in sync for form POST.
  applyMode(modeForSelectedOption());
  codeArea.value = editor.getValue();

  // Editor status bar (line, column, total lines, byte size).
  const statusEl = document.getElementById("code-editor-status");
  const encoder = typeof TextEncoder !== "undefined" ? new TextEncoder() : null;

  const updateStatus = function () {
    if (!statusEl) {
      return;
    }
    const pos = editor.getCursorPosition();
    const text = editor.getValue();
    const lines = editor.session.getLength();
    const bytes = encoder ? encoder.encode(text).length : text.length;
    statusEl.textContent =
      "Ln " +
      (pos.row + 1) +
      ", Col " +
      (pos.column + 1) +
      "  ·  " +
      lines +
      " line" +
      (lines !== 1 ? "s" : "") +
      "  ·  " +
      bytes.toLocaleString() +
      " B";
  };

  updateStatus();
  editor.session.on("change", function () {
    codeArea.value = editor.getValue();
    updateStatus();
  });
  editor.selection.on("changeCursor", updateStatus);
  document.addEventListener("arena:problem-layout-resize", function () {
    editor.resize();
  });

  // Language-change confirmation.
  const modalEl = document.getElementById("language-change-confirm-modal");
  const targetEl = document.getElementById("language-change-target");
  const confirmBtn = document.getElementById("language-change-confirm-btn");

  let previousValue = langSelect.value;
  // Track the stub of the currently selected language so we can detect whether
  // the user has written anything meaningful beyond the default boilerplate.
  let previousStub = stubForSelectedOption();

  const applySelectedLanguage = function () {
    applyMode(modeForSelectedOption());
    editor.session.setValue(stubForSelectedOption(), -1);
    editor.focus();
  };

  const editorIsUnmodified = function () {
    const current = editor.getValue();
    return current === "" || current === previousStub;
  };

  // Set while a loaded file switches the language: the select's own `change`
  // must still reach other listeners (the language-policy notice), but must
  // not replace the file's code with the new language's stub.
  let loadingFile = false;
  const adoptSelectedLanguage = function () {
    previousValue = langSelect.value;
    previousStub = stubForSelectedOption();
    applyMode(modeForSelectedOption());
  };

  setupFileUpload();

  function setupFileUpload() {
    const upload = window.ArenaCodeUpload;
    const fileInput = document.getElementById("code-file-input");
    const messageEl = document.getElementById("code-file-message");
    if (!upload || !fileInput) {
      return;
    }
    const fileModalEl = document.getElementById("code-file-confirm-modal");
    const fileNameEl = document.getElementById("code-file-confirm-name");
    const fileConfirmBtn = document.getElementById("code-file-confirm-btn");
    const fileModal =
      fileModalEl && fileNameEl && fileConfirmBtn ? bootstrap.Modal.getOrCreateInstance(fileModalEl) : null;
    let pendingFile = null;

    const showMessage = function (text) {
      if (!messageEl) return;
      messageEl.textContent = text;
      messageEl.hidden = !text;
    };

    const applyFile = function (file) {
      const options = Array.prototype.map.call(langSelect.options, function (option) {
        return { value: option.value, sourceFilename: option.dataset.sourceFilename || "" };
      });
      const target = upload.languageForFile(options, file.name, langSelect.value);
      if (target !== langSelect.value) {
        loadingFile = true;
        langSelect.value = target;
        langSelect.dispatchEvent(new Event("change", { bubbles: true }));
        loadingFile = false;
      }
      editor.session.setValue(file.text, -1);
      editor.focus();
    };

    fileInput.addEventListener("change", function () {
      const file = fileInput.files && fileInput.files[0];
      // Cleared at once so choosing the same file again still fires `change`.
      fileInput.value = "";
      if (!file) return;
      showMessage("");
      if (upload.sizeError(file.size)) {
        showMessage(upload.sizeError(file.size));
        return;
      }
      file.arrayBuffer().then(
        function (buffer) {
          const result = upload.decodeSource(buffer);
          if (result.error) {
            showMessage(result.error);
            return;
          }
          const loaded = { name: file.name, text: result.text };
          if (editorIsUnmodified() || !fileModal) {
            applyFile(loaded);
            return;
          }
          pendingFile = loaded;
          fileNameEl.textContent = file.name;
          fileModal.show();
        },
        function () {
          showMessage("The selected file could not be read.");
        }
      );
    });

    if (fileModal) {
      fileConfirmBtn.addEventListener("click", function () {
        if (pendingFile) applyFile(pendingFile);
        pendingFile = null;
        fileModal.hide();
      });
      fileModalEl.addEventListener("hidden.bs.modal", function () {
        pendingFile = null;
      });
    }
  }

  if (!modalEl || !targetEl || !confirmBtn) {
    // Without the modal we still track changes so highlighting stays correct.
    langSelect.addEventListener("change", function () {
      if (loadingFile) {
        adoptSelectedLanguage();
        return;
      }
      previousStub = stubForSelectedOption();
      previousValue = langSelect.value;
      applySelectedLanguage();
    });
    return;
  }

  const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
  let pendingValue = null;
  let confirmed = false;

  langSelect.addEventListener("change", function () {
    if (loadingFile) {
      adoptSelectedLanguage();
      return;
    }
    pendingValue = langSelect.value;
    const option = langSelect.options[langSelect.selectedIndex];

    // Skip the confirmation modal when the editor only contains the previous
    // language's boilerplate — there is nothing meaningful to lose.
    if (editorIsUnmodified()) {
      previousStub = option ? option.dataset.stub || "" : "";
      previousValue = pendingValue;
      applySelectedLanguage();
      pendingValue = null;
      return;
    }

    targetEl.textContent = option ? option.text : "";
    modal.show();
  });

  confirmBtn.addEventListener("click", function () {
    confirmed = true;
    previousValue = pendingValue;
    previousStub = stubForSelectedOption();
    // Confirmed change: re-highlight and replace the code with the new stub.
    applySelectedLanguage();
    modal.hide();
  });

  // Revert the combobox if the modal was dismissed without confirming.
  modalEl.addEventListener("hidden.bs.modal", function () {
    if (!confirmed && pendingValue !== null) {
      langSelect.value = previousValue;
    }
    confirmed = false;
    pendingValue = null;
  });
});
