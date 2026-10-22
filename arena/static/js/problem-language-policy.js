/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 The NOCA Authors (see AUTHORS)
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 */

/**
 * Problem detail language-policy guard.
 *
 * When the "submit for problem set" box is ticked and the selected language is
 * one the set does not accept (data-set-allowed="0"), shows why and disables
 * Submit until the student picks another language or unticks the box. It never
 * changes the selected language or the code. The server enforces the same rule.
 */
(function (root) {
  "use strict";

  /**
   * Wire the guard to the problem-detail elements.
   *
   * @param {Document} doc Document holding the submission form.
   * @returns {Function|null} The re-evaluation function, or null when not applicable.
   */
  function initLanguagePolicy(doc) {
    const optin = doc.getElementById("problem-set-optin");
    const langSelect = doc.getElementById("language-select");
    const submitBtn = doc.getElementById("submit-btn");
    const messageEl = doc.getElementById("language-policy-message");
    if (!optin || !langSelect || !submitBtn || !messageEl) {
      return null;
    }

    const evaluate = function () {
      const option = langSelect.options[langSelect.selectedIndex] || null;
      const invalid = optin.checked && option !== null && option.dataset.setAllowed === "0";
      if (invalid) {
        messageEl.textContent =
          "This language is not allowed in problem set " +
          (optin.dataset.problemSetName || "") +
          ". Choose another language or untick the box to submit as free practice.";
      } else {
        messageEl.textContent = "";
      }
      messageEl.hidden = !invalid;
      submitBtn.disabled = invalid;
    };

    optin.addEventListener("change", evaluate);
    langSelect.addEventListener("change", evaluate);
    // The language-change modal reverts the select programmatically, without a
    // change event, when it is dismissed.
    const modalEl = doc.getElementById("language-change-confirm-modal");
    if (modalEl) {
      modalEl.addEventListener("hidden.bs.modal", evaluate);
    }
    evaluate();
    return evaluate;
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { initLanguagePolicy: initLanguagePolicy };
  }
  if (root && root.document) {
    root.document.addEventListener("DOMContentLoaded", function () {
      initLanguagePolicy(root.document);
    });
  }
})(typeof window !== "undefined" ? window : null);
