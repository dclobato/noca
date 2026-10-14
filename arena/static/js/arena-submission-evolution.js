//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * Copy action of the solution evolution page.
 *
 * Each "Copy code" button names, in `data-evolution-copy`, the JSON data block
 * holding its attempt's stored source. Copying that block -- rather than the
 * rendered lines -- leaves out line numbers, diff markers and the lines removed
 * from the previous attempt, and keeps the original line terminators.
 */
(function () {
    "use strict";

    var RESET_DELAY_MS = 2000;

    function bind(button) {
        var source = document.getElementById(button.getAttribute("data-evolution-copy"));
        var status = document.getElementById(button.getAttribute("data-evolution-copy-status"));
        var label = button.querySelector("[data-evolution-copy-label]");
        if (!source || !label) {
            return;
        }
        var idleLabel = label.textContent;

        function showResult(text, announcement) {
            label.textContent = text;
            if (status) {
                status.textContent = announcement;
            }
            window.setTimeout(function () {
                label.textContent = idleLabel;
                button.disabled = false;
            }, RESET_DELAY_MS);
        }

        button.addEventListener("click", function () {
            var text;
            try {
                text = JSON.parse(source.textContent);
            } catch (error) {
                showResult("Copy failed", "The code could not be copied.");
                return;
            }
            button.disabled = true;
            if (status) {
                status.textContent = "";
            }
            window.NocaClipboard.copyText(text).then(function () {
                showResult("Copied", "Code copied to the clipboard.");
            }).catch(function () {
                showResult("Copy failed", "The code could not be copied.");
            });
        });
    }

    document.querySelectorAll("[data-evolution-copy]").forEach(bind);
}());
