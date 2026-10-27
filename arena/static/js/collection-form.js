// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/** Collection descriptions use the shared editorial editor and preview. */
(function () {
  'use strict';
  document.addEventListener('DOMContentLoaded', function () {
    var form = document.getElementById('collection-form');
    var textarea = document.getElementById('collection-description-editor');
    var feedback = document.getElementById('collection-description-client-error');
    if (!form || !textarea || !feedback) return;
    var editor = window.NocaStatementEditor ? window.NocaStatementEditor.create({
      textareaId: textarea.id, allowLinks: true, allowImages: true
    }) : null;
    var cm = editor && editor.mde && editor.mde.codemirror;
    var input = cm ? cm.getInputField() : textarea;
    if (cm) textarea.required = false; // Validate and focus the visible editor.
    input.setAttribute('aria-required', 'true');
    var description = input.getAttribute('aria-describedby') || textarea.getAttribute('aria-describedby') || '';
    input.setAttribute('aria-describedby', (description + ' ' + feedback.id).trim());
    var serverError = document.getElementById('collection-description-error');
    if (serverError) input.setAttribute('aria-invalid', 'true');
    // Match Python str.strip(): Unicode whitespace plus U+001C–U+001F, excluding U+FEFF.
    var whitespace = '[\\u0009-\\u000d\\u001c-\\u0020\\u0085\\u00a0\\u1680\\u2000-\\u200a' +
      '\\u2028\\u2029\\u202f\\u205f\\u3000]';
    var isWhitespace = new RegExp('^' + whitespace + '$');
    function strip(value) {
      var start = 0;
      var end = value.length;
      while (start < end && isWhitespace.test(value[start])) start++;
      while (end > start && isWhitespace.test(value[end - 1])) end--;
      return value.slice(start, end);
    }
    var limit = Number(textarea.dataset.maxlengthCodepoints);
    function validate() {
      var source = editor ? editor.value() : textarea.value;
      var value = strip(source.replace(/\r\n?/g, '\n'));
      var message = !value ? 'Description is required.' :
        (Array.from(value).length > limit ? 'Description must be at most 20,000 characters.' : '');
      if (serverError && serverError.dataset.clientRevalidatable === 'true') {
        [textarea, input].forEach(function (field) {
          var ids = (field.getAttribute('aria-describedby') || '').split(/\s+/);
          field.setAttribute('aria-describedby', ids.filter(function (id) { return id !== serverError.id; }).join(' '));
        });
        serverError.remove();
        serverError = null;
      }
      feedback.textContent = message;
      feedback.classList.toggle('d-block', !!message);
      var invalid = !!(message || serverError);
      input.setAttribute('aria-invalid', invalid ? 'true' : 'false');
      textarea.setAttribute('aria-invalid', invalid ? 'true' : 'false');
      return !message;
    }
    function revalidate() { if (serverError || feedback.textContent) validate(); }
    if (cm) cm.on('change', revalidate);
    else textarea.addEventListener('input', revalidate);
    form.addEventListener('submit', function (event) {
      if (editor) editor.syncToTextarea();
      if (!validate()) {
        event.preventDefault();
        if (cm) cm.focus();
        else textarea.focus();
      }
    });
  });
})();
