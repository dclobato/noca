// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * Mandatory-notice pop-up.
 *
 * Opens `#announcement-required-modal` as soon as the page is ready and keeps
 * the Acknowledge button disabled until the checkbox is ticked. The modal's
 * static backdrop and disabled keyboard dismissal are declared on the element;
 * this script owns the open-on-load, the checkbox-to-button coupling and the
 * view report. The server re-checks the acknowledgment on every page, so
 * nothing here is a security boundary.
 *
 * View report: a compulsory class notice carries `data-view-url`. Once the
 * modal is actually on screen (`shown.bs.modal`), one POST to that URL records
 * the first view of that single notice. Nothing is sent while the page is
 * prepared, and the page never holds the URL of a notice it does not show. A
 * failed report is ignored: acknowledging records the view as well.
 */
(function () {
  'use strict';

  document.addEventListener('DOMContentLoaded', function () {
    var modal = document.getElementById('announcement-required-modal');
    if (!modal || typeof bootstrap === 'undefined') return;

    var checkbox = document.getElementById('announcement-acknowledge');
    var submit = document.getElementById('announcement-acknowledge-submit');
    if (checkbox && submit) {
      submit.disabled = !checkbox.checked;
      checkbox.addEventListener('change', function () {
        submit.disabled = !checkbox.checked;
      });
    }

    var viewUrl = modal.getAttribute('data-view-url');
    if (viewUrl) {
      modal.addEventListener('shown.bs.modal', function () {
        fetch(viewUrl, { method: 'POST', credentials: 'same-origin' }).catch(function () {});
      }, { once: true });
    }

    bootstrap.Modal.getOrCreateInstance(modal).show();
  });
})();
