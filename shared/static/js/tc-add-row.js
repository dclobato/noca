// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

// Shared inline "Add test case" rows for the Web and Arena judgment-data pages.
// New cases are appended to `#tc-add-rows` and submitted with that page's add
// form (fields `tc_in_N` / `tc_out_N` / `tc_explanation_N` /
// `tc_is_sample_N`). Inputs are associated with the form by id via the `form`
// attribute (`data-tc-form-id` on the add button, default "tc-add-form"), so the
// rows may live outside the form element. No-op when the add anchors are absent.
//
// The row follows the problem's *stored strategy*, never validator-source
// presence, passed as its test-case output policy on the add button
// (`data-tc-output-policy`, default "required"):
//
// - "required" (standard): input, expected output, and the sample toggle;
// - "ignored" (interactive): input only and no sample toggle -- the input
//   parametrizes the validator, and a bare input would reveal a secret without
//   showing what to do with it;
// - "optional" (output checker): input, output for samples, and the sample toggle.

(function () {
  "use strict";

  var POLICIES = { required: true, ignored: true, optional: true };

  // Starts past the rows the server re-emitted after a failed save, so a new row
  // cannot reuse an index and silently overwrite one the author already typed.
  var tcRowCount = 0;

  function normalizePolicy(value) {
    return POLICIES[value] ? value : "required";
  }

  function bindRemove(button) {
    if (button.dataset.tcRemoveBound === "true") return;
    button.dataset.tcRemoveBound = "true";
    button.addEventListener("click", function () {
      var row = button.closest(".noca-inline-entry");
      var next = row.nextElementSibling || row.previousElementSibling;
      if (window.NocaTestcaseExplanations) window.NocaTestcaseExplanations.dispose(row);
      row.remove();
      var target = next ? next.querySelector('textarea[name^="tc_in_"]') : document.getElementById('tc-add-row-btn');
      if (target) target.focus();
    });
  }

  // The markup of one row, without touching the DOM, so its strategy rules can
  // be checked on their own.
  function rowMarkup(i, formId, policy) {
    policy = normalizePolicy(policy);
    var showOutput = policy !== "ignored";
    var showSample = policy !== "ignored";
    var inputId = "tc_in_" + i;
    var outputId = "tc_out_" + i;
    var explanationId = "tc_explanation_" + i;
    return (
      '<button type="button" class="btn-close position-absolute top-0 end-0 m-2"' +
      ' aria-label="Remove" data-tc-add-remove></button>' +
      '<div class="row g-2">' +
      '  <div class="' + (showOutput ? 'col-12 col-md-6' : 'col-12') + '">' +
      '    <label class="form-label" for="' + inputId + '">Input</label>' +
      '    <textarea name="tc_in_' + i + '" id="' + inputId + '" rows="6" form="' + formId + '"' +
      '              maxlength="10240" class="form-control form-control-sm font-monospace"></textarea>' +
      '  </div>' +
      (showOutput ?
      '  <div class="col-12 col-md-6">' +
      '    <label class="form-label" for="' + outputId + '">' +
      (policy === "optional" ? "Sample output" : "Expected output") + '</label>' +
      '    <textarea name="tc_out_' + i + '" id="' + outputId + '" rows="6" form="' + formId + '"' +
      '              maxlength="10240" class="form-control form-control-sm font-monospace"></textarea>' +
      '  </div>' : '') +
      '  <div class="col-12">' +
      '    <label class="form-label" for="' + explanationId + '">Explanation (optional)</label>' +
      '    <textarea name="tc_explanation_' + i + '" id="' + explanationId + '" rows="2" form="' + formId + '"' +
      '              class="form-control form-control-sm" data-testcase-explanation' +
      '              aria-describedby="tc_explanation_help_' + i + '"' +
      '              placeholder="Explain why this test case produces its expected output…"></textarea>' +
      '    <div class="form-text" id="tc_explanation_help_' + i + '">' +
      'Optional Markdown: **bold**, $math$, tables, Mermaid, Graphviz, and NOCA directives. ' +
      'External links, images, and raw HTML are not allowed. ' +
      '<button type="button" class="btn btn-link btn-sm p-0 align-baseline" ' +
      'data-bs-toggle="modal" data-bs-target="#syntaxModal">Syntax examples</button> ' +
      (showSample ? 'Only public sample explanations are shown to contestants.'
                  : 'Notes for judges; interactive cases are never shown to contestants.') +
      '</div>' +
      '  </div>' +
      '</div>' +
      (showSample ?
      '<div class="form-check mt-2">' +
      '  <input type="checkbox" name="tc_is_sample_' + i + '" id="tc_sample_' + i + '"' +
      '         value="true" form="' + formId + '" class="form-check-input">' +
      '  <label class="form-check-label" for="tc_sample_' + i + '">' +
      (showOutput ? 'Sample — show input/output to contestants' : 'Sample — show input to contestants') +
      '</label>' +
      '</div>' : '')
    );
  }

  function addTcRow(formId, policy) {
    var container = document.getElementById("tc-add-rows");
    if (!container) return;
    var i = tcRowCount++;
    var div = document.createElement("div");
    div.className = "noca-inline-entry mb-3 position-relative";
    div.innerHTML = rowMarkup(i, formId, policy);
    bindRemove(div.querySelector("[data-tc-add-remove]"));
    container.appendChild(div);
    if (window.NocaTestcaseExplanations) window.NocaTestcaseExplanations.init(div);
    div.querySelector("#tc_in_" + i).focus();
  }

  function init() {
    var btn = document.getElementById("tc-add-row-btn");
    if (!btn) return;
    tcRowCount = parseInt(btn.dataset.tcNextIndex || "0", 10) || 0;
    var formId = btn.dataset.tcFormId || "tc-add-form";
    var policy = normalizePolicy(btn.dataset.tcOutputPolicy);
    document.querySelectorAll("[data-tc-add-remove]").forEach(bindRemove);
    btn.addEventListener("click", function () {
      addTcRow(formId, policy);
    });
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { rowMarkup: rowMarkup, normalizePolicy: normalizePolicy };
  }
  if (typeof document !== "undefined") {
    document.addEventListener("DOMContentLoaded", init);
  }
})();
