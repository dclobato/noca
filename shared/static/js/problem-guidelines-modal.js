// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * Problem authoring guidelines modal (`_partials/problem_guidelines_modal.html`).
 *
 * Opens the modal on every visit to the validation-strategy chooser, so the
 * guidelines are read before a problem is started, and switches the visible
 * language. Every language is already rendered by `noca-markdown.js`; this
 * script only toggles which pane is shown.
 */
(function () {
  'use strict';

  document.addEventListener('DOMContentLoaded', function () {
    var modalEl = document.getElementById('problem-guidelines-modal');
    if (!modalEl) return;

    var radios = modalEl.querySelectorAll('[data-guidelines-language]');
    var panes = modalEl.querySelectorAll('[data-guidelines-pane]');

    function showLanguage(language) {
      for (var i = 0; i < panes.length; i += 1) {
        panes[i].classList.toggle('d-none', panes[i].getAttribute('data-guidelines-pane') !== language);
      }
    }

    for (var i = 0; i < radios.length; i += 1) {
      radios[i].addEventListener('change', function (event) {
        if (event.target.checked) showLanguage(event.target.value);
      });
    }

    if (modalEl.hasAttribute('data-noca-guidelines-autoshow') && window.bootstrap) {
      window.bootstrap.Modal.getOrCreateInstance(modalEl).show();
    }
  });
})();
