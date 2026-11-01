//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

// Row selection on the failed/held list. Ticking rows selects only those rows;
// "all filtered results" is a separate submit button the server resolves across
// every page, so nothing here decides which submissions a batch contains.

"use strict";

const failureForm = document.getElementById("failure-select-form");
const pageToggle = document.getElementById("failure-select-page");
const rowsButton = document.getElementById("failure-prepare-rows");
const statusEl = document.getElementById("failure-selection-status");
const rowChecks = Array.from(document.querySelectorAll(".failure-row-check"));

function refreshSelection() {
    const ticked = rowChecks.filter((box) => box.checked).length;
    if (rowsButton) {
        rowsButton.disabled = ticked === 0;
    }
    if (pageToggle) {
        pageToggle.checked = ticked > 0 && ticked === rowChecks.length;
        pageToggle.indeterminate = ticked > 0 && ticked < rowChecks.length;
    }
    if (statusEl) {
        statusEl.textContent =
            `${ticked} ticked on this page. Ticking rows selects only those rows; ` +
            "the second button selects every page.";
    }
}

pageToggle?.addEventListener("change", () => {
    rowChecks.forEach((box) => {
        box.checked = pageToggle.checked;
    });
    refreshSelection();
});
rowChecks.forEach((box) => box.addEventListener("change", refreshSelection));
failureForm?.addEventListener("reset", () => window.setTimeout(refreshSelection, 0));
refreshSelection();
