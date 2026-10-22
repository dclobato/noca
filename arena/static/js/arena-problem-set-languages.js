/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 The NOCA Authors (see AUTHORS)
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 */

/**
 * Problem-set language policy form.
 *
 * Enables the language checkboxes only while "Selected languages" is chosen.
 * Presentation only: the server validates the mode and the selection.
 */
document.addEventListener("DOMContentLoaded", function () {
  "use strict";

  const form = document.querySelector("[data-language-policy-form]");
  if (!form) {
    return;
  }
  const choices = form.querySelector("[data-language-choices]");
  const radios = form.querySelectorAll("[data-language-mode]");
  if (!choices || radios.length === 0) {
    return;
  }

  const sync = function () {
    const selected = form.querySelector("[data-language-mode][value='SELECTED']");
    const enabled = Boolean(selected && selected.checked);
    choices.querySelectorAll("input[type='checkbox']").forEach(function (box) {
      box.disabled = !enabled;
    });
  };

  radios.forEach(function (radio) {
    radio.addEventListener("change", sync);
  });
  sync();
});
